from tests.test_store import Case, message
from harness_bridge.routing import Router


class Routing(Case):
    def setUp(self):
        super().setUp()
        self.r = Router(self.s, 1)
        for sid, h in [("a", "codex"), ("b", "codex"), ("c", "opencode")]:
            self.s.sql(
                "insert into sessions values(?,?,'.','model',?,?,null,'base',0)",
                sid,
                h,
                sid,
                self.t,
            )
            self.s.put("selected:" + h, sid)
        self.i = 0

    def feed(self, text="", **opts):
        self.i += 1
        u = message(self.i, text, **opts)
        self.s.atomic(self.s.accept, 1, [u])
        row = self.s.one("select * from inbox where state='new'")
        if row:
            self.s.atomic(self.r.consume, row)

    def last(self):
        return self.s.one("select * from jobs order by rowid desc")

    def test_auth(self):
        self.feed("/codex x", owner=2)
        self.feed("/codex x", chat=dict(type="group", id=1))
        self.feed("/codex x", forward_origin={})
        self.feed("/unknown")
        self.assertIsNone(self.last())
        self.assertEqual(self.s.one("select count(*) from notes")[0], 1)

    def test_no_hidden_target_and_reply(self):
        s = self.s
        self.r.action("select", "b", None)
        self.assertIsNone(s.get("next"))
        self.feed("one")
        self.feed("note")
        self.assertIsNone(self.last())
        self.assertEqual(s.one("select count(*) from notes")[0], 2)
        s.sql("insert into routes(mid,sid) values(99,'a')")
        s.atomic(s.recover)
        self.feed("reply", reply_to_message={"message_id": 99})
        self.assertEqual(self.last()["sid"], "a")
        self.assertEqual(s.get("selected:codex"), "b")
        self.assertEqual(s.get("selected:opencode"), "c")

    def test_timer(self):
        self.t += 899
        self.feed("/codex a")
        self.assertEqual(self.last()["state"], "ready")
        self.t += 910
        self.feed("/codex b")
        self.assertEqual(self.s.one("select count(*) from buttons")[0], 0)
        self.feed("/opencode c")
        self.assertEqual(self.last()["state"], "held")
        self.r.action("cancel", self.last()["id"])
        self.assertEqual(self.last()["state"], "cancelled")

    def test_callback(self):
        self.t += 900
        self.feed("/opencode a")
        s = self.s
        while row := s.claim():
            s.atomic(s.receipt, row, dict(message_id=100))
        k = s.one("select id from buttons order by rowid")[0]
        cb = dict(id="q", message=message(100)["message"], data=k)
        for i, owner in enumerate([2, 1, 1]):
            cb["from"] = {"id": owner}
            s.atomic(s.accept, 1, [dict(callback_query=cb, update_id=10 + i)])
            if row := s.one("select * from inbox where state='new'"):
                s.atomic(self.r.consume, row)
            self.assertEqual(self.last()["state"], "held" if not i else "ready")
        self.assertFalse(s.one("select * from buttons"))
