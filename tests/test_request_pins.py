import json
from unittest.mock import Mock, patch

from harness_bridge import channels, goal_cards, request_pins, worker
from harness_bridge.adapters import Turn
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import NotSent, Offline
from harness_bridge.stats import App
from harness_bridge.store import Store
from harness_bridge.transport import drain
from tests.test_store import Case, message


class RequestPins(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.s.put("voice", "text")
        self.app = App(self.s, 1)
        self.app.receive([])
        for sid, client in (("a", "codex"), ("b", "opencode"), ("c", "codex")):
            register(self.s, (sid, client, str(ROOT), "model", sid, self.t))
        self.pins = {99}
        self.calls = []
        self.bot = Mock(owner=1)
        self.bot.call.side_effect = self.api

    def api(self, op, **params):
        self.calls.append((op, params))
        if op == "pinChatMessage":
            self.assertTrue(params["disable_notification"])
            self.pins.add(params["message_id"])
        if op == "unpinChatMessage":
            self.pins.discard(params["message_id"])
        if op in ("sendMessage", "sendVoice"):
            return dict(message_id=500 + len(self.calls))
        return True

    def flush(self):
        for _ in range(60):
            if not drain(self.s, self.bot):
                return
        self.fail("outbox loop")

    def add(self, sid, mid, state="running", **fields):
        j = str(mid)
        body = dict(text="work", files=[], **fields)
        self.s.sql(
            "insert into jobs values(?,?,?,?,?,?,?,?,?,null)",
            j, self.t, mid, sid, self.app.session(sid)["h"], state, json.dumps(body), None, self.t,
        )
        if state == "running":
            self.started(j)
        return j

    def started(self, j):
        sid = self.app.job(j)["sid"]
        self.app.live[j] = Turn(self.app.session(sid), self.app.events)
        self.s.atomic(self.app.event, j, "started", {"turn": "turn-" + j})

    def finish(self, j, text="done", status="completed"):
        self.s.atomic(self.app.event, j, "end", dict(text=text, status=status))

    def test_three_including_voice_and_an_independent_goal(self):
        self.add("a", 11)
        self.add("b", 12)
        self.s.sql("insert into routes(mid,sid) values(33,'c')")
        voice = message(13, "", voice={"file_id": "sample", "file_size": 30},
                        reply_to_message=message(33)["message"], date=self.t)
        self.app.receive([voice])
        with patch.object(self.app, "launch"):
            self.app.pump()
        j = self.s.one("select id from jobs where mid=13")[0]
        self.s.sql("update jobs set state='running' where id=?", j)
        self.started(j)
        self.flush()
        self.assertEqual(self.pins, {11, 12, 13, 99})
        goal_cards.sync(self.s, "a", dict(status="active", objective="keep this"))
        self.flush()
        goal = self.s.get("goal_pin:a")["mid"]
        self.finish("12", status="succeeded")
        self.assertIn(12, self.pins)
        self.flush()
        self.assertEqual(self.pins, {11, 13, 99, goal})
        self.finish("11")
        self.finish(j)
        self.flush()
        self.assertEqual(self.pins, {99, goal})
        self.assertFalse(any(op == "deleteMessage" and p["message_id"] in (11, 12, 13)
                             for op, p in self.calls))
        self.assertEqual(request_pins.active(self.s), [])

    def test_queue_question_progress_and_stop(self):
        self.add("a", 11)
        self.add("a", 12, state="queued")
        self.app.event("11", "progress", {"text": "still thinking"})
        self.app.event("11", "ask", {"request": dict(id="q", method="form",
                       params=dict(fields=[dict(key="name", type="string")]))})
        self.flush()
        self.assertEqual(self.pins, {11, 99})
        self.finish("11", status="interrupted")
        self.flush()
        self.assertEqual(self.pins, {99})
        self.s.sql("update jobs set state='running' where id='12'")
        self.started("12")
        self.flush()
        self.assertEqual(self.pins, {12, 99})
        channels.set_channel(self.s, "a", False)
        self.flush()
        self.assertEqual(self.pins, {99})

    def test_results_before_end_and_repeated_start(self):
        self.add("a", 11)
        self.app.event("11", "started", {"turn": "turn-11"})
        self.app.event("11", "session_reply", dict(mid="one", text="first"))
        self.flush()
        self.assertEqual(self.pins, {11, 99})
        self.app.event("11", "session_reply", dict(mid="two", text="last"))
        self.flush()
        self.finish("11")
        self.flush()
        self.assertEqual(self.pins, {99})
        self.assertEqual(sum(m == "pinChatMessage" for m, _ in self.calls), 1)

    def test_outage_restart_last_page_and_new_job_in_same_session(self):
        self.add("a", 11)
        self.flush()
        self.finish("11", "word " * 1400)
        self.assertTrue(drain(self.s, self.bot))
        self.assertEqual(self.pins, {11, 99})
        self.bot.call.side_effect = NotSent("offline")
        self.assertFalse(drain(self.s, self.bot))
        self.s.db.close()
        self.t += 10
        self.s = Store(self.folder, lambda: self.t)
        self.addCleanup(self.s.db.close)
        self.app = App(self.s, 1)
        self.s.atomic(worker.resume, self.app)
        self.add("a", 12)
        self.bot.call.side_effect = self.api
        self.flush()
        self.assertEqual(self.pins, {12, 99})
        self.assertIn(("unpinChatMessage", {"chat_id": 1, "message_id": 11}), self.calls)
        self.assertEqual(sum(op == "sendMessage" for op, _ in self.calls), 2)

    def test_reply_unknown_until_confirmed(self):
        self.add("a", 11)
        self.flush()
        self.finish("11")
        self.bot.call.side_effect = Offline("timeout")
        drain(self.s, self.bot)
        missing = self.s.one("select id from outbox where state='unknown'")[0]
        self.assertEqual(self.pins, {11, 99})
        self.bot.call.side_effect = self.api
        self.app.more("received", missing)
        self.flush()
        self.assertEqual(self.pins, {99})

    def test_late_pin_and_cancel_before_send(self):
        self.add("a", 11)
        row = self.s.claim()
        self.assertEqual(row["method"], "pinChatMessage")
        self.finish("11", status="interrupted")
        self.pins.add(11)
        self.s.atomic(self.s.receipt, row, True)
        self.add("b", 12)
        channels.set_channel(self.s, "b", False)
        self.flush()
        self.assertEqual(self.pins, {99})
        self.assertEqual([p["message_id"] for op, p in self.calls if op == "unpinChatMessage"], [11])

    def test_no_pin_for_goal_note_or_manual_pin(self):
        self.add("a", 11, goal=True)
        self.add("b", 12, note=3)
        self.app.receive([message(111, "", pinned_message={"message_id": 13})])
        self.add("c", 13)
        self.flush()
        self.assertEqual(self.pins, {99})
        self.assertEqual(request_pins.active(self.s), [])

    def test_failed_pin_does_not_block_result(self):
        self.add("a", 11)
        self.bot.call.side_effect = Offline("pinChatMessage HTTP 400")
        drain(self.s, self.bot)
        self.bot.call.side_effect = self.api
        self.finish("11")
        self.flush()
        self.assertEqual(self.pins, {99})
        self.assertTrue(any(op == "sendMessage" for op, _ in self.calls))
        self.assertFalse(any(op == "unpinChatMessage" for op, _ in self.calls))

    def test_owner_repin_while_waiting_keeps_message(self):
        self.add("a", 11)
        self.flush()
        self.app.receive([message(111, "", pinned_message={"message_id": 11})])
        self.finish("11")
        self.flush()
        self.assertEqual(self.pins, {11, 99})
        self.assertFalse(self.s.one("select 1 from notes"))

    def test_crash_in_unpin_retries_only_the_removal(self):
        self.add("a", 11)
        self.flush()
        self.finish("11")
        while drain(self.s, self.bot):
            if self.s.one("select 1 from outbox where method='unpinChatMessage'"):
                break
        while row := self.s.claim():
            if row["method"] == "unpinChatMessage":
                break
            self.s.atomic(self.s.receipt, row, True)
        self.assertEqual(row["method"], "unpinChatMessage")
        self.s.atomic(self.s.recover, 1)
        self.s.atomic(self.s.recover, 1)
        self.flush()
        self.assertEqual(self.pins, {99})
        self.assertEqual(sum(m == "sendMessage" for m, _ in self.calls), 1)
        self.assertEqual(sum(m == "unpinChatMessage" for m, _ in self.calls), 1)

    def test_voice_failure_waits_for_text_fallback(self):
        self.s.put("voice", "voice")
        self.add("a", 11)
        self.flush()
        self.finish("11", "Ответ")
        with patch("harness_bridge.transport.synth", side_effect=ValueError("no voice")):
            self.assertTrue(drain(self.s, self.bot))
        self.assertEqual(self.pins, {11, 99})
        self.flush()
        self.assertEqual(self.pins, {99})
        self.assertEqual(sum(m == "sendMessage" for m, _ in self.calls), 1)
