from tests import test_route
from harness_bridge.interactive import Interactive
from harness_bridge.adapters import Turn
import queue, json


class Dialog(test_route.Routing):
    def running(self):
        self.r = Interactive(self.s, 1)
        self.feed("/codex run")
        a = self.last()["id"]
        self.s.sql("update jobs set state='running',turn='one'")
        self.r.live[a] = Turn(self.r.session("b"), queue.Queue())
        return a

    def test_queue(self):
        a = self.running()
        self.feed("/codex x")
        j = self.last()["id"]
        self.r.action("queue", j, a)
        self.feed("/edit " + j + " y")
        self.assertEqual(json.loads(self.last()["body"])["text"], "y")
        self.r.action("drop", j)
        self.assertEqual(self.last()["state"], "cancelled")
        self.feed("/codex steer")
        self.r.action("steer", self.last()["id"], a)
        self.assertEqual(self.r.live[a].commands.get_nowait(), ("steer", "steer"))
        self.feed("/codex late")
        self.s.sql("update jobs set state='done' where id=?", a)
        self.r.action("replace", self.last()["id"], a)
        self.assertEqual(self.last()["state"], "held")

    def test_questions(self):
        a = self.running()
        self.r.ask(
            a,
            dict(
                id=1,
                method="item/tool/requestUserInput",
                params=dict(
                    questions=[
                        dict(id="one", question="?", options=[dict(label="ok")]),
                        dict(id="two", question="??"),
                    ]
                ),
            ),
        )
        self.r.ask(a, dict(id=2, method="permission", params=dict(action="test")))
        self.feed("ordinary")
        self.assertTrue(self.s.one("select * from notes"))
        q, p = [x[0] for x in self.s.sql("select id from questions order by rowid")]
        self.r.answer(p, "yes", False)
        self.assertTrue(self.r.live[a].commands.empty())
        self.r.answer(p, False, True)
        self.r.answer(p, True, True)
        self.assertEqual(self.r.live[a].commands.get_nowait()[1][2]["decision"], "reject")
        self.r.answer(q, "ok", True)
        q2 = self.s.one("select id from questions where state='waiting'")[0]
        self.r.answer(q2, "free", False)
        self.assertEqual(len(self.r.live[a].commands.get_nowait()[1]["result"]["answers"]), 2)
        self.r.ask(
            a,
            dict(id="f", method="form", params=dict(fields=[dict(key="one", type="multiselect")])),
        )
        self.r.answer(self.s.one("select id from questions where state='waiting'")[0], "a,b", False)
        self.assertEqual(self.r.live[a].commands.get_nowait()[1][2]["answer"]["one"], ["a", "b"])
