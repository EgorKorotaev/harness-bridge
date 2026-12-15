import json
from unittest.mock import patch, Mock
from queue import Queue

from harness_bridge import drivers
from harness_bridge import indexer
from harness_bridge import catalog
from harness_bridge.adapters import Turn
from harness_bridge.archive import history
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline
from examples.echo import Echo
from harness_bridge.stats import App
from tests.test_store import Case, message, SOURCE_DIR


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
        with patch("harness_bridge.catalog.Codex", return_value=self.codex):
            self.assertEqual(indexer.sync(self.s, "codex"), 1)
            self.assertEqual(self.codex.call.call_count, 1)
            self.assertEqual(
                [x["data"] for x in history(self.s, {"sid": "same"}, True)],
                ["answerMarker", "prompt"],
            )
            self.assertNotIn("answerMarker", "".join(self.s.db.iterdump()))
            self.assertEqual(history(self.s, {"query": "answerMarker"})["items"], [])
            self.info["cwd"] = str(SOURCE_DIR)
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

        with patch("harness_bridge.catalog.oc", side_effect=api):
            self.assertEqual(drivers.read(self.s, local)[0]["body"], "yes")
            with self.assertRaises(PermissionError):
                drivers.read(self.s, "same")
        with patch("harness_bridge.catalog.oc", side_effect=Offline("unavailable")):
            with self.assertRaises(Offline):
                drivers.read(self.s, local)

    def test_external_ids_never_alias_drafts_or_inherit_privacy(self):
        one = ("same", "codex", str(ROOT), "m", "private title", 1)
        two = ("same", "opencode", str(ROOT), "m", "visible title", 2)
        first = register(self.s, one)
        self.s.put("private:" + first, True)
        with patch("harness_bridge.indexer.discover", return_value=[two]):
            self.assertEqual(indexer.sync(self.s, "opencode"), 1)
        second = register(self.s, two)
        self.assertNotEqual(first, second)
        self.assertTrue(catalog.visible(self.s, second, ROOT))
        ids = [
            register(self.s, ("new-remote", h, str(ROOT), "m", h, 3)) for h in ("codex", "opencode")
        ]
        self.assertNotEqual(*ids)
        for sid in ids:
            self.assertFalse(sid.startswith("new-"))
            self.assertEqual(drivers.external(self.s, sid), "new-remote")

    def test_legacy_new_prefix_preserves_privacy_and_resume(self):
        for bound in (False, True):
            sid = "new-legacy-" + str(bound)
            row = (sid, "opencode", str(ROOT), "m", "hidden", 1)
            s = self.s
            s.sql("insert into sessions values(?,?,?,?,?,?,null,'base',0)", *row)
            if bound:
                s.sql("insert into bindings values(?,?,?)", "opencode", sid, sid)
            self.assertFalse(drivers.is_draft(s, sid))
            s.put("private:" + sid, True)
            self.assertFalse(catalog.refresh_metadata(s, row))
            self.assertEqual(register(s, row), sid)
            with self.assertRaises(PermissionError):
                drivers.read(s, sid)
            s.put("private:" + sid, False)
            self.assertTrue(catalog.refresh_metadata(s, row))
            self.assertFalse(drivers.is_draft(s, sid))
            with patch.object(
                drivers.get("opencode"), "messages", return_value=[("m", 1, "assistant", "result")]
            ) as messages:
                self.assertEqual(drivers.read(s, sid)[0]["body"], "result")
                messages.assert_called_once_with(sid, str(ROOT))
            self.assertFalse(
                Turn(
                    dict(App(s, 1).session(sid), is_draft=drivers.is_draft(s, sid)), Queue()
                ).is_draft
            )

    def test_legacy_ambiguous_draft_does_not_expose_a_second_copy(self):
        row = ("new-" + "a" * 20, "opencode", str(ROOT), "m", "draft", 1)
        self.s.sql("insert into sessions values(?,?,?,?,?,?,null,'base',0)", *row)
        self.s.put("private:" + row[0], True)
        self.assertTrue(drivers.is_draft(self.s, row[0]))
        with self.assertRaises(Offline):
            catalog.refresh_metadata(self.s, row)
        self.assertEqual(self.s.one("select count(*) from sessions")[0], 1)

    def test_real_draft_and_same_remote_id_stay_separate(self):
        row = ("new-local", "opencode", str(ROOT), "m", "draft", 1)
        sid = register(self.s, row, draft=True)
        remote = register(self.s, row)
        self.assertNotEqual(remote, sid)
        self.assertTrue(drivers.is_draft(self.s, sid))
        self.assertFalse(drivers.is_draft(self.s, remote))

    def test_reserved_id_survives_filtered_metadata(self):
        private = ("held", "codex", str(ROOT), "m", "private", 1)
        self.s.put("private:held", True)
        self.assertFalse(catalog.refresh_metadata(self.s, private))
        self.assertIsNone(self.s.one("select sid from sessions where sid=?", "held"))
        other = register(self.s, ("held", "opencode", str(ROOT), "m", "visible", 1))
        self.assertNotEqual(other, "held")
        self.assertEqual(drivers.external(self.s, other), "held")
        self.s.put("private:held", False)
        self.assertTrue(catalog.refresh_metadata(self.s, private))
        self.assertEqual(register(self.s, private), "held")

    def test_missing_adapter_cannot_fall_back_to_codex(self):
        from harness_bridge import dialogs
        from harness_bridge import pickup

        register(self.s, ("example", "unknown", str(ROOT), "m", "Fixture", 1))
        with patch("harness_bridge.pickup.Codex") as codex, patch("harness_bridge.pickup.oc") as oc:
            dialogs.connect(App(self.s, 1), "example")
            with self.assertRaises(Offline):
                pickup.snapshot("unknown", "example")
            codex.assert_not_called()
            oc.assert_not_called()

    def test_echo_disconnected_and_restored(self):
        # A developer can run this suite with the example already registered.
        registry = patch.dict(drivers.ADAPTERS)
        registry.start()
        self.addCleanup(registry.stop)
        drivers.ADAPTERS.pop("echo", None)
        s = self.s
        s.put("voice", "text")
        register(s, ("new-example", "echo", str(ROOT), "echo", "Fixture", 1), draft=True)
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
        with patch("harness_bridge.adapters.oc") as oc:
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
        from harness_bridge import dialogs

        register(self.s, ("sid", "codex", str(ROOT), "m", "Example", 2))
        with patch(
            "harness_bridge.drivers.read", return_value=[dict(id="new", role="user", body="another", at=2)]
        ):
            dialogs.history(App(self.s, 1), "sid", 0, 1, "deleted")
        body = json.loads(self.s.claim()["body"])
        self.assertIn("История изменилась", body["text"])
        self.assertNotIn("another", body["text"])
