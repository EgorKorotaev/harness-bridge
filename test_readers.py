import json
from unittest.mock import patch, Mock
from queue import Queue

import drivers
import indexer
import catalog
from adapters import Turn
from archive import history
from catalog import ROOT, register
from clients import Offline
from examples.echo import Echo
from stats import App
from test_store import Case, message


class Readers(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.info = dict(id="same", cwd=str(ROOT), updatedAt=1, name="Example")
        self.codex = Mock()

    def test_metadata_then_empty_page(self):
        def reply(op, **kw):
            if op == "thread/list":
                return dict(data=[self.info])
            if op == "thread/read":
                return dict(thread=self.info)
            if op == "thread/turns/list":
                if not kw.get("cursor"):
                    return dict(
                        data=[dict(id="tool", items=[dict(type="reasoning")])], nextCursor="two"
                    )
                return dict(
                    data=[
                        dict(
                            id="second",
                            startedAt=2,
                            items=[
                                dict(
                                    id="one",
                                    type="userMessage",
                                    content=[dict(type="text", text="prompt")],
                                ),
                                dict(
                                    id="two",
                                    type="agentMessage",
                                    text="answerMarker<voice>speech</voice>",
                                ),
                            ],
                        )
                    ]
                )
            self.fail(op)

        self.codex.call.side_effect = reply
        with patch("catalog.Codex", return_value=self.codex):
            self.assertEqual(indexer.sync(self.s, "codex"), 1)
            self.assertEqual(self.codex.call.call_count, 1)
            self.assertEqual(
                [x["data"] for x in history(self.s, {"sid": "same"}, True)],
                ["answerMarker", "prompt"],
            )
            self.assertNotIn("answerMarker", "".join(self.s.db.iterdump()))
            self.assertEqual(history(self.s, {"query": "answerMarker"})["items"], [])
            self.info["cwd"] = str(ROOT / "harness-bridge")
            with self.assertRaises(Offline):
                drivers.read(self.s, "same")

    def test_equal_ids_and_privacy(self):
        for h in ("codex", "opencode"):
            local = register(self.s, ("same", h, str(ROOT), "m", "Example", 2))
        self.assertNotEqual(local, "same")
        self.s.put("private:same", True)
        self.s.sql("update sessions set mode='full' where sid='same'")
        self.assertEqual(self.s.one("select mode from sessions where sid=?", local)[0], "base")
        self.assertEqual(drivers.external(self.s, local), "same")

        def api(path, **kw):
            if path == "session/same":
                return dict(data=dict(id="same", location=dict(directory=str(ROOT))))
            if not kw.get("cursor"):
                return dict(data=[dict(type="idle")], cursor=dict(next="next"))
            return dict(
                data=[
                    dict(
                        id="result",
                        type="assistant",
                        content=[dict(type="text", text="yes")],
                        time=dict(created=1),
                    )
                ]
            )

        with patch("catalog.oc", side_effect=api):
            self.assertEqual(drivers.read(self.s, local)[0]["body"], "yes")
            with self.assertRaises(PermissionError):
                drivers.read(self.s, "same")
        with patch("catalog.oc", side_effect=Offline("unavailable")):
            with self.assertRaises(Offline):
                drivers.read(self.s, local)

    def test_echo_disconnected_and_restored(self):
        self.assertNotIn("echo", drivers.ADAPTERS)
        s = self.s
        s.put("voice", "text")
        register(s, ("new-example", "echo", str(ROOT), "echo", "Fixture", 1))
        app = App(s, 1)
        self.assertEqual(app.session("new-example")["h"], "echo")
        with patch.dict(drivers.ADAPTERS, echo=Echo()):
            self.assertEqual(catalog.models("echo"), [("echo", [])])
            t = Turn(app.session("new-example"), Queue())
            t.run("alpha")
            sid = t.sid
            self.assertTrue(sid.startswith("echo_"))
            self.assertIn("alpha", list(t.events.queue)[-1][-1]["text"])
        session = dict(app.session("new-example"), sid=sid)
        with patch("adapters.oc") as oc:
            t = Turn(session, Queue())
            t.run("beta")
            self.assertEqual(t.events.get()[1], "error")
            oc.assert_not_called()
        with patch.dict(drivers.ADAPTERS, echo=Echo()):
            t = Turn(session, Queue())
            t.run("gamma")
            self.assertEqual(t.sid, sid)
            self.assertIn("gamma", list(t.events.queue)[-1][-1]["text"])

    def test_delivery_metadata_only(self):
        s = self.s
        register(s, ("x", "codex", str(ROOT), "m", "Example", 1))
        app = App(s, 1)
        for i, mode in enumerate(("text", "voice", "both", "mirror")):
            marker = "DeliveryMarker" + str(i)
            s.put("voice", mode)
            job = str(i)
            s.sql(
                "insert into jobs values(?,?,?,'x','codex','done',?,null,?,null)",
                job,
                self.t,
                100 + i,
                json.dumps(dict(text="ask", files=[])),
                self.t,
            )
            app.deliver(app.job(job), marker + "<voice>speech" + marker + "</voice>", {}, True)
            row = s.claim()
            self.assertIn(marker, json.loads(row["body"]).get("text", row["body"]))
            s.atomic(s.receipt, row, {"message_id": 51 + i})
            s.accept(
                1, [message(200 + i, "hi", reply_to_message=message(51 + i, marker)["message"])]
            )
            s.sql("update inbox set state='done'")
            self.assertNotIn(marker, " ".join(s.db.iterdump()))
            self.assertIsNotNone(s.one("select sid from routes where mid=?", 51 + i))
            s.checkpoint()
            for f in self.folder.glob("bridge.sqlite*"):
                self.assertNotIn(marker.encode(), f.read_bytes(), f.name)

    def test_completed_input_metadata_only(self):
        body = json.dumps(dict(text="unique-text-410", files=[], parent_mid=10))
        self.s.sql("insert into jobs(id,body,state) values('abc',?,'running')", body)
        self.s.sql("update jobs set state='done' where id='abc'")
        saved = self.s.one("select body from jobs where id='abc'")[0]
        self.assertEqual(json.loads(saved), dict(parent_mid=10))

    def test_stale_history_button_does_not_change_message(self):
        import dialogs

        register(self.s, ("sid", "codex", str(ROOT), "m", "Example", 2))
        with patch(
            "drivers.read", return_value=[dict(id="new", role="user", body="another", at=2)]
        ):
            dialogs.history(App(self.s, 1), "sid", 0, 1, "deleted")
        body = json.loads(self.s.claim()["body"])
        self.assertIn("История изменилась", body["text"])
        self.assertNotIn("another", body["text"])
