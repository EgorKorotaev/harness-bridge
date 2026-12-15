from unittest.mock import Mock

from harness_bridge import channels
from harness_bridge import cleanup
from harness_bridge import goal_cards
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline
from tests.test_store import Case
from harness_bridge.transport import drain


class Pins(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 88)
        self.seen = []
        for sid, h in (("x", "codex"), ("y", "codex"), ("z", "opencode")):
            register(self.s, (sid, h, str(ROOT), "m", "Fixture " + sid, self.t))
            channels.set_channel(self.s, sid, True, owner=88)
        self.bot = Mock(owner=88)
        self.bot.call.side_effect = self.api
        self.mid = 100

    def api(self, method, **body):
        self.seen.append((method, body))
        if method == "sendMessage":
            self.mid += 1
            return dict(message_id=self.mid)
        if method == "editMessageText":
            return dict(message_id=body["message_id"])
        return True

    def sync(self, sid, text="task", state="active"):
        self.s.atomic(goal_cards.sync, self.s, sid, dict(objective=text, status=state))

    def flush(self):
        for i in range(20):
            if not drain(self.s, self.bot):
                return
        self.fail("loop")

    def calls(self, method):
        return [r for op, r in self.seen if op == method]

    def test_only_own_goal(self):
        self.sync("x")
        self.sync("y")
        self.sync("z")
        self.sync("x")
        self.flush()
        self.assertEqual([x["message_id"] for x in self.calls("pinChatMessage")], [101, 102])
        self.assertFalse(cleanup.candidates(self.s, "x", 88, 0))
        self.assertNotIn(101, cleanup.close_ids(self.s, "x", 88))
        self.sync("x", "revised")
        self.flush()
        self.assertEqual(self.calls("editMessageText")[0]["message_id"], 101)
        self.s.atomic(self.s.recover, 88)
        self.sync("x", "revised")
        self.flush()
        self.assertEqual(len(self.calls("sendMessage")), 2)
        self.sync("x", state="paused")
        self.sync("x", state="paused")
        self.flush()
        self.assertEqual(self.calls("unpinChatMessage"), [dict(chat_id=88, message_id=101)])
        self.assertEqual(self.calls("deleteMessage"), [dict(chat_id=88, message_id=101)])
        self.sync("x")
        self.flush()
        channels.set_channel(self.s, "x", False)
        self.flush()
        self.assertEqual([x["message_id"] for x in self.calls("unpinChatMessage")], [101, 103])
        self.assertNotIn("unpinAllChatMessages", dict(self.seen))

    def test_inflight_pause_and_edit(self):
        self.sync("x")
        self.sync("x", "changed")
        self.flush()
        self.assertEqual(len(self.calls("sendMessage")), 1)
        self.assertIn("changed", self.calls("editMessageText")[0]["text"])
        self.sync("y")
        sent = self.s.claim()
        self.sync("y", state="complete")
        self.s.atomic(self.s.receipt, sent, {"message_id": 888})
        self.flush()
        self.assertEqual(len(self.calls("pinChatMessage")), 1)
        self.assertEqual(self.calls("deleteMessage")[-1]["message_id"], 888)

    def test_pin_fails_without_restarting_goal(self):
        self.sync("y")
        drain(self.s, self.bot)
        self.bot.call.side_effect = Offline("HTTP 400")
        self.flush()
        self.assertEqual(self.s.get("pin_error:y"), "pinChatMessage")
        self.sync("y")
        self.assertIsNone(self.s.claim())
        self.assertIsNone(self.s.one("select 1 from jobs"))
        self.t += 301
        self.sync("y")
        self.bot.call.side_effect = self.api
        self.flush()
        self.assertEqual(len(self.calls("sendMessage")), 1)
        self.assertEqual(self.calls("pinChatMessage")[0]["message_id"], 101)
        self.assertFalse(self.s.get("pin_error:y"))

    def test_return_to_first_pending_version(self):
        self.sync("x", "First")
        self.sync("x", "Second")
        self.sync("x", "First")
        self.flush()
        self.assertFalse(self.calls("editMessageText"))
