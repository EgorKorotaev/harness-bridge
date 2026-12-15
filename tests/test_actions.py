import json
import queue
from unittest.mock import Mock, patch

from harness_bridge import actions
from harness_bridge import channels
from harness_bridge import native_actions as native
from harness_bridge.adapters import Turn
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline
from harness_bridge.stats import App
from tests.test_store import Case, message


class Actions(Case):
    def setUp(self):
        super().setUp()
        self.a = App(self.s, 1)
        self.s.put("owner", 1)
        self.a.receive([])
        for sid, h in (("t", "codex"), ("o", "opencode")):
            register(self.s, (sid, h, str(ROOT), "model · high", "QA", self.t))
        self.s.sql("insert into routes(mid,sid) values(8,'o'),(9,'t')")

    def send(self, cmd, ref=8):
        opts = {"reply_to_message": {"message_id": ref}} if ref else {}
        self.a.receive([message(20, cmd, date=self.t, **opts)])
        with patch.object(self.a, "launch"):
            self.a.pump()
        row = self.s.claim()
        self.assertEqual(row["method"], "sendMessage")
        self.s.atomic(self.s.receipt, row, {"message_id": 21})
        return json.loads(row["body"])

    def test_explicit_target(self):
        self.s.put("selected:codex", "t")
        body = self.send("/goal test")
        key = body["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        cb = {"message": {"message_id": 21}, "data": key, "id": "test"}
        for _ in range(2):
            self.s.atomic(self.a.callback, cb)
        jobs = list(self.s.sql("select * from jobs"))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["sid"], "o")
        self.assertEqual(json.loads(jobs[0]["body"])["native"], {"name": "goal", "arg": "test"})

    def test_discovery(self):
        with patch(
            "harness_bridge.native_actions.commands", return_value={"review": "", "next-ticket": "Описание"}
        ):
            actions.show(self.a, 2, "o", "_extras", "", None)
        body = json.loads(self.s.claim()["body"])
        self.assertIn("/next-ticket · Описание", body["text"])
        self.assertNotIn("/review", body["text"])

    def test_hidden_and_busy(self):
        self.s.put("private:o", True)
        self.assertIn("недоступен", self.send("/actions")["text"])
        self.s.put("private:o", False)
        self.s.sql("insert into jobs(id,sid,state) values('old','o','running')")
        actions.submit(self.a, 22, "o", {"name": "review", "arg": ""})
        self.assertFalse(self.s.one("select 1 from jobs where mid=22"))

    def test_no_visible_secret(self):
        self.assertNotIn("sensitive", self.send("/review token=sensitive")["text"])

    def test_obsolete_target_disarmed(self):
        target = {"sid": "t", "h": "codex", "expires": self.t + 50}
        self.s.put("next", target)
        self.s.put("cards:1", [7])
        self.a.message({"message_id": 19, "text": "no target"})
        self.assertTrue(self.s.one("select 1 from notes where id=19"))
        self.a.receive([message(20, "/actions", date=self.t)])
        self.a.pump()
        self.assertIsNone(self.s.get("next"))
        self.assertNotIn(7, self.s.get("cards:1"))

    def test_fork_point(self):
        self.s.put("result_ref:8", "opencode:o:msg_assistant")
        self.assertIn("Включая", self.send("/fork")["text"])
        item = json.loads(self.s.one("select action from buttons order by rowid")[0])
        self.assertEqual(item[-1]["point"], "msg_assistant")
        msg = {"type": "assistant", "id": "msg_assistant", "time": {"completed": 1}}
        api = Mock(return_value={"data": [{"id": "next"}, msg]})
        self.assertEqual(native.boundary(api, "", "msg_assistant"), {"before": "next"})
        api.return_value = {"data": [msg]}
        self.assertRaises(Offline, native.boundary, api, "", "msg_assistant")

    def test_no_fake_boundary(self):
        self.assertIn("границы", self.send("/fork")["text"])

    def test_acceptance_not_replay(self):
        self.s.sql("insert into jobs(id,mid,sid,state) values('a',1,'o','running')")
        self.a.event(
            "a", "native_sent", {"anchor": "first", "watch": True, "name": "goal", "arg": ""}
        )
        self.assertEqual(channels.get(self.s, "o")["anchor"], "first")
        self.assertEqual(self.a.job("a")["state"], "done")

    def test_fork_result_separate(self):
        self.s.sql("insert into jobs(id,mid,sid,state) values('a',1,'t','running')")
        self.a.event("a", "forked", {"row": ("child", "codex", str(ROOT), "model", "QA", self.t)})
        self.assertEqual(self.a.session("child")["mode"], "base")
        self.assertEqual(self.a.job("a")["sid"], "t")
        self.assertEqual(json.loads(self.s.claim()["route"])["sid"], "child")

    def test_open_command(self):
        turn = Turn(self.a.session("o"), queue.Queue())
        act = {"name": "next-ticket", "arg": "one", "description": "QA"}
        calls = []

        def fake(path, data=None, **params):
            if path == "session/o":
                return {"data": {"id": "o", "location": {"directory": str(ROOT)}, "time": {}}}
            if path == "session/active":
                return {"data": {}}
            if path == "session/o/message":
                return {"data": []}
            calls.append((path, data))
            raise Offline("uncertain")

        with (
            patch("harness_bridge.native_actions.oc", fake),
            patch("harness_bridge.native_actions.commands", return_value={"next-ticket": "QA"}) as names,
        ):
            self.assertRaisesRegex(Offline, "не подтверждена", native.opencode_action, turn, act)
            names.return_value = {"next-ticket": "changed"}
            self.assertRaisesRegex(Offline, "изменилась", native.opencode_action, turn, act)
        self.assertEqual(calls, [("session/o/command", {"name": "next-ticket", "text": "one"})])

    def codex(self, act, kind=None):
        turn = Turn(self.a.session("t"), queue.Queue())
        turn.session.update(action=act, collaboration="plan")
        c = Mock()
        c.events = queue.Queue()
        c.events.put({"method": "turn/started", "params": {"turn": {"id": "z"}}})
        if kind:
            c.events.put(
                {
                    "method": "item/completed",
                    "params": {
                        "item": {
                            "type": kind,
                            "id": "i",
                            "text": "plan",
                            "review": "ok" if kind == "exitedReviewMode" else "",
                        }
                    },
                }
            )
        c.events.put(
            {"method": "turn/completed", "params": {"turn": {"id": "z", "status": "completed"}}}
        )
        c.call.return_value = {
            "thread": {"id": "t", "cwd": str(ROOT)},
            "model": "model",
            "reviewThreadId": "t",
            "sandbox": {"type": "workspaceWrite"},
            "turn": {"id": "z"},
        }
        with patch("harness_bridge.adapters.available", return_value=True):
            result = turn.codex(c, "test", [])
        return result, c.call.call_args_list

    def test_plan_and_review(self):
        result, calls = self.codex(None, "plan")
        self.assertEqual(result["text"], "plan")
        self.assertEqual(
            next(x for x in calls if x.args[0] == "turn/start").kwargs["collaborationMode"]["mode"],
            "plan",
        )
        result, calls = self.codex({"name": "review", "arg": ""}, "exitedReviewMode")
        self.assertEqual(result["text"], "ok")
        self.assertIn("review/start", [x.args[0] for x in calls])

    def test_compact(self):
        result, calls = self.codex({"name": "compact", "arg": ""})
        self.assertIn("/compact", result["text"])
        self.assertNotIn("turn/start", [x.args[0] for x in calls])

    def test_goal_controls(self):
        for op, method in (
            ("pause", "thread/goal/set"),
            ("resume", "thread/goal/set"),
            ("clear", "thread/goal/clear"),
        ):
            c = Mock()
            native.goal_change(c, "t", op)
            self.assertEqual(c.call.call_args.args[0], method)
            self.assertEqual(c.call.call_args.kwargs["threadId"], "t")
            self.assertNotIn("objective", c.call.call_args.kwargs)

    def test_native_goal_without_fake_turn(self):
        turn = Turn(self.a.session("o"), queue.Queue())

        def fake(path, data=None, **params):
            if path == "session/o":
                return {"data": {"id": "o", "location": {"directory": str(ROOT)}, "time": {}}}
            if path == "session/active":
                return {"data": {}}
            if path == "session/o/message":
                return {"data": [{"id": "prior"}]}
            self.assertEqual((path, data), ("session/o/command", {"name": "goal", "text": "test"}))
            return None

        with (
            patch("harness_bridge.native_actions.oc", fake),
            patch("harness_bridge.native_actions.commands", return_value={"goal": "QA"}),
        ):
            native.opencode_action(turn, {"name": "goal", "arg": "test"})
        _, kind, result = turn.events.get_nowait()
        self.assertEqual(kind, "native_sent")
        self.assertEqual(result["anchor"], "prior")
        self.assertTrue(result["watch"])
        self.assertIsNone(turn.turn)

    def test_record_native_boundary(self):
        self.s.send(
            "sendMessage", {"sid": "t", "result": True, "rid": "codex:t:turn:msg"}, text="answer"
        )
        self.s.atomic(self.s.receipt, self.s.claim(), {"message_id": 88})
        self.assertIn("Включая", self.send("/fork", 88)["text"])
        btn = json.loads(self.s.one("select action from buttons order by rowid")[0])
        self.assertEqual(btn[-1]["point"], "turn")

    def test_live_goal_pause(self):
        self.s.sql("insert into jobs(id,mid,sid,state) values('a',1,'t','running')")
        turn = Turn(self.a.session("t"), queue.Queue())
        turn.session["goal"] = True
        self.a.live["a"] = turn
        actions.submit(self.a, 42, "t", {"name": "goal", "arg": "pause"})
        self.assertEqual(turn.commands.get_nowait(), ("goal_control", "pause"))
        self.assertEqual(self.s.one("select count(*) from jobs")[0], 1)
