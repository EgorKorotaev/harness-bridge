import json
from unittest.mock import Mock, patch
from harness_bridge.event_stream import parse
from harness_bridge.oc_history import History
from tests.test_store import Case


def fixture():
    return [
        dict(id="u", type="user", time=dict(created=1)),
        dict(
            id="a",
            type="assistant",
            time=dict(created=2, completed=3),
            finish="stop",
            content=[dict(type="text", text="waiting")],
        ),
        dict(id="i", type="idle", outcome="succeeded", time=dict(created=4)),
        dict(
            id="s",
            type="synthetic",
            metadata=dict(source="shell"),
            time=dict(created=5),
        ),
        dict(
            id="b",
            type="assistant",
            time=dict(created=6, completed=7),
            finish="stop",
            content=[dict(type="text", text="ready")],
        ),
        dict(id="z", type="idle", outcome="succeeded", time=dict(created=8)),
    ]


class Incidents(Case):
    def test_scoped_turn_ends_at_first_idle(self):
        for rows in [fixture(), fixture()[:4]]:
            h = History("u")
            h.poll(Mock(return_value=dict(data=rows[::-1])), "", Mock(metrics={}))
            self.assertEqual(h.result()["text"], "waiting")
            self.assertEqual(h.anchor, "i")

    def test_stream(self):
        for k, d in [
            ("session.step.ended", dict(sessionID="branch", assistantMessageID="b")),
            ("permission.asked", dict(sessionID="branch", id="q")),
            ("form.created", dict(form=dict(sessionID="branch"))),
        ]:
            self.assertEqual(
                parse(b"data: " + json.dumps(dict(type=k, data=d)).encode())[:2],
                ("branch", k),
            )
        self.assertIsNone(parse(b'data: {"type":"session.reasoning.delta"}'))


from harness_bridge.catalog import ROOT, register
from harness_bridge.stats import App
from harness_bridge.transport import drain
from harness_bridge.clients import NotSent, Offline


class BridgeCase(Case):
    def setUp(self):
        super().setUp()
        self.a = App(self.s, 1)
        self.s.put("owner", 1)
        self.s.put("voice", "text")
        register(self.s, ("sid", "opencode", str(ROOT), "model", "QA", self.t))
        self.s.sql(
            """insert into jobs values('j',?,19,'sid','opencode','done','{"text":"x","files":[]}','u',?,'end')""",
            self.t,
            self.t,
        )
        self.bot = Mock(owner=1)

    def deliver(self, rid, text):
        self.a.deliver(dict(self.a.job("j"), rid=rid), text, {}, True)

    def rows(self):
        return list(self.s.sql("select * from outbox order by id"))


class Results(BridgeCase):
    def test_answers(self):
        for rid, text in [
            ("a", "first"),
            ("b", "second"),
            ("b", "second"),
            ("c", "first"),
        ]:
            self.deliver(rid, text)
        self.assertEqual(len(self.rows()), 3)
        for i in range(3):
            self.s.atomic(self.s.receipt, self.s.claim(), dict(message_id=50 + i))
        self.s.atomic(self.s.recover)
        self.assertTrue(all(json.loads(r["body"]) == {} for r in self.rows()))
        self.assertIs(self.s.get("result:a"), True)
        self.deliver("a", "first")
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.s.one("select sid from routes where mid=50")[0], "sid")

    def test_reconnect(self):
        self.deliver("a", "hello")
        self.bot.call.side_effect = [NotSent("connect"), dict(message_id=9)]
        self.assertFalse(drain(self.s, self.bot))
        self.s.atomic(self.s.recover)
        self.t += 10
        self.assertTrue(drain(self.s, self.bot))
        self.assertEqual(self.rows()[0]["state"], "sent")

    def test_lost_receipt(self):
        self.deliver("a", "abcd " * 2500)
        self.bot.call.side_effect = [dict(message_id=1), Offline("network")]
        for _ in range(2):
            drain(self.s, self.bot)
        self.assertFalse(self.s.claim())
        self.s.atomic(self.s.recover)
        self.a.delivery_alerts()
        self.a.delivery_alerts()
        self.assertEqual(sum(bool(json.loads(x["route"]).get("alert")) for x in self.rows()), 1)
        self.a.more("received", self.rows()[1]["id"])
        self.assertEqual(self.s.claim()["id"], self.rows()[2]["id"])
        self.assertEqual(self.rows()[0]["state"], "sent")


from harness_bridge import channels


class Destinations(BridgeCase):
    def test_isolation(self):
        register(self.s, ("other", "opencode", str(ROOT), "model", "QA2", self.t))
        channels.accepted(self.s, self.a.job("j"), "u", 1)
        channels.set_channel(self.s, "other", True, owner=1)
        self.assertEqual(channels.classify(self.s, "sid", dict(type="user", id="u")), "telegram")
        self.assertEqual(channels.classify(self.s, "sid", dict(type="user", id="pc")), "unknown")
        self.assertEqual(
            channels.classify(self.s, "sid", dict(type="synthetic", id="event")),
            "internal",
        )
        channels.publish(self.a, "sid", "a", "A")
        channels.publish(self.a, "other", "b", "B")
        self.a.more("channel_off", "sid", 1)
        self.assertFalse(channels.publish(self.a, "sid", "late", "late"))
        self.s.atomic(self.s.recover)
        self.assertTrue(channels.get(self.s, "other")["on"])
        self.assertEqual(json.loads(self.s.claim()["route"])["sid"], "other")
        channels.accepted(self.s, self.a.job("j"), "new", 1)
        self.assertTrue(channels.get(self.s, "sid")["on"])

    def test_no_legacy_grant(self):
        self.s.put("notify:sid", True)
        self.assertFalse(channels.publish(self.a, "sid", "x", "reply"))
        self.assertFalse(self.rows())


from harness_bridge.session_feed import process, newer


class Feed(BridgeCase):
    def setUp(self):
        super().setUp()
        channels.accepted(self.s, self.a.job("j"), "u", 1)

    def feed(self, rows, questions=()):
        process(self.a, self.a.session("sid"), channels.get(self.s, "sid"), rows, questions)

    def test_continuation(self):
        self.feed(fixture()[1:])
        self.feed(fixture()[1:])
        self.assertEqual(len(self.rows()), 2)
        self.assertIn("ready", self.rows()[-1]["body"])
        self.assertEqual(channels.get(self.s, "sid")["anchor"], "z")

    def test_tool_and_partial(self):
        row = fixture()[1]
        row["finish"] = "tool-calls"
        self.feed([row])
        self.assertFalse(self.rows())
        row = fixture()[4]
        row["finish"] = None
        self.feed([row])
        self.assertEqual(channels.get(self.s, "sid")["anchor"], "a")
        row["finish"] = "stop"
        row["content"].extend([dict(type="text", text="x")] * 2)
        self.feed([row])
        self.assertEqual(len(self.rows()), 1)

    def test_pagination(self):
        data = [dict(id=str(n)) for n in range(500, -1, -1)]

        def api(path, limit, cursor=None, **kw):
            start = int(cursor or 0)
            return dict(
                data=data[start : start + limit],
                cursor=dict(next=str(start + limit) if start + limit < len(data) else None),
            )

        self.assertEqual(len(newer(api, "", "0")), 500)
        with self.assertRaises(Offline):
            newer(Mock(return_value=dict(data=[], cursor=dict(next="1"))), "", "0")

    def test_no_replay_after_toggle(self):
        original = channels.get(self.s, "sid")
        channels.set_channel(self.s, "sid", False)
        process(self.a, self.a.session("sid"), original, fixture()[1:])
        self.assertFalse(self.rows())


class Background(BridgeCase):
    def setUp(self):
        super().setUp()
        channels.accepted(self.s, self.a.job("j"), "u", 1)
        self.req = dict(
            method="permission",
            id="q1",
            params=dict(
                id="q1",
                sessionID="sid",
                source=dict(messageID="b"),
                resources=["*"],
                action="shell",
            ),
        )
        self.data = fixture()[1:5]
        self.data[0]["content"].append(dict(type="tool", state=dict(metadata=dict(shellID="sh"))))
        self.data[2]["metadata"].update(shellID="sh", jobID="sh", state="completed")
        self.data[-1]["finish"] = None

    def sync(self, rows, questions):
        self.s.atomic(
            process,
            self.a,
            self.a.session("sid"),
            channels.get(self.s, "sid"),
            rows,
            questions,
        )

    def test_external(self):
        self.sync(self.data, [self.req])
        self.sync([], [self.req])
        self.assertIn("ждёт разрешения", self.a.status())
        self.assertEqual(len([r for r in self.rows() if json.loads(r["route"]).get("question")]), 1)
        self.sync([], [])
        self.assertFalse(self.s.one("select 1 from questions where state='waiting'"))

    def test_verified(self):
        self.s.sql("update sessions set mode='full'")
        with patch(
            "harness_bridge.session_feed.oc",
            side_effect=[
                dict(data=dict(id="sid", location=dict(directory=str(ROOT)))),
                dict(data=[self.req["params"]]),
                {},
            ],
        ) as api:
            self.sync(self.data, [self.req])
            self.sync([], [self.req])
            self.assertEqual(api.call_count, 3)

    def test_untrusted(self):
        self.s.sql("update sessions set mode='full'")
        self.data[2]["metadata"]["shellID"] = "other"
        with patch("harness_bridge.session_feed.oc") as api:
            self.sync(self.data, [self.req])
            api.assert_not_called()
        self.assertTrue(self.s.one("select 1 from questions where state='waiting'"))

    def test_switch(self):
        self.sync(self.data, [self.req])
        channels.set_channel(self.s, "sid", False)
        self.assertFalse(self.s.one("select 1 from questions where state='waiting'"))

    def test_external_form_once(self):
        req = dict(
            method="form",
            id="f",
            params=dict(
                id="f",
                sessionID="sid",
                fields=[dict(type="string", key="choice", title="Test")],
            ),
        )
        self.sync(self.data, [req])
        q = self.s.one("select id from questions where state='waiting'")[0]
        with patch("harness_bridge.clients.oc", return_value=dict(data=[req["params"]])) as api:
            self.a.answer(q, "Green", False)
            self.a.answer(q, "Blue", False)
            self.assertEqual(api.call_count, 2)


class Once(BridgeCase):
    def test_explicit(self):
        from harness_bridge.archive import notify

        row = tuple(self.a.session("sid"))[:6]
        ident = notify(self.s, row, "notify", dict(kind="defer"))["request_id"]
        self.assertFalse(self.rows())
        self.s.atomic(self.s.recover)
        for i in range(2):
            notify(
                self.s,
                row,
                "notify",
                dict(text="done", kind="requested", request_id=ident),
            )
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(channels.get(self.s, "sid").get("on"))
        self.s.atomic(self.s.receipt, self.s.claim(), dict(message_id=7))
        self.assertEqual(self.s.one("select sid from routes where mid=7")[0], "sid")
        with self.assertRaises(PermissionError):
            notify(self.s, row, "notify", dict(text="extra", kind="progress"))


class CodexFeed(BridgeCase):
    def test_writer_and_reader(self):
        from harness_bridge.codex_feed import ingest

        self.s.sql("update sessions set h='codex'")
        self.s.sql("update jobs set h='codex'")
        channels.accepted(self.s, self.a.job("j"), "u", 1)
        self.a.event("j", "activity", {})
        turns = [
            dict(
                id="u",
                status="completed",
                completedAt=2,
                items=[
                    dict(id="1", type="agentMessage", text="skip", phase="commentary"),
                    dict(id="2", type="agentMessage", text="ok", phase="final_answer"),
                ],
            )
        ]
        channels.publish(self.a, "sid", "u:2", "ok")
        ingest(self.a, self.a.session("sid"), channels.get(self.s, "sid"), turns)
        self.assertEqual(len(self.rows()), 1)

    def test_goal_route(self):
        from tests.test_store import message

        register(self.s, ("cod", "codex", str(ROOT), "model", "QA", self.t))
        self.s.put("selected:codex", "cod")
        self.a.receive([])
        self.a.receive([message(3, "/goal read only", date=self.t)])
        with patch.object(self.a, "launch"):
            self.a.pump()
        self.assertIsNone(self.s.one("select * from jobs where mid=3"))
        self.a.action("native", 3, "cod", "goal", "read only", None)
        submit = next(
            a
            for (a,) in self.s.sql("select action from buttons")
            if json.loads(a)[0] == "native_submit"
        )
        self.a.action(*json.loads(submit))
        row = self.s.one("select * from jobs where mid=3")
        self.assertEqual(row["sid"], "cod")
        self.assertTrue(json.loads(row["body"])["goal"])
        self.assertEqual(json.loads(row["body"])["text"], "read only")


from harness_bridge.output import pages, visible_size


class Pages(BridgeCase):
    def test_limit(self):
        for size in (1024, 4096):

            def render(n):
                return pages("a" * n, "", voice=size == 1024)

            self.assertEqual(len(render(size)), 1)
            self.assertEqual(len(render(size + 1)), 2)
            self.assertTrue(all(visible_size(x) <= size for x in render(size)))
        for length in (22600, 39000, 47000):
            parts = pages("😀abc" * length, "title", voice=True)
            self.assertTrue(
                all(visible_size(x) <= (1024 if i == 0 else 4096) for i, x in enumerate(parts))
            )
            self.assertEqual(sum(p.count("😀") for p in parts), length)
            self.assertTrue(parts[-1].endswith(f"[{len(parts)}/{len(parts)}]"))

    def test_quote(self):
        text = (
            "Вводная. " * 18
            + "\n\n"
            + ("Первая строка\n" * 70)
            + "[первая](https://a)\n\n[вторая](https://b)\n"
            + "\n".join("строка" for _ in range(90))
        )
        html = pages(text, "QA")[0]
        self.assertEqual(html.count("<blockquote expandable>"), 1)
        self.assertEqual(html.count("<a href="), 2)
        self.assertTrue(html.index("Вводная") < html.index("<blockquote"))

    def test_both(self):
        self.s.put("voice", "both")
        self.deliver("a", "one<voice>Привет</voice>")
        self.assertEqual(len(self.rows()), 1)
        r = self.rows()[0]
        self.assertEqual(r["method"], "sendVoice")
        self.assertIn("one", json.loads(r["body"])["caption"])

    def test_both_fallback(self):
        self.s.put("voice", "both")
        self.deliver("a", "word " * 5000 + "<voice>Привет</voice>")
        self.bot.call.return_value = dict(message_id=7)
        with patch("harness_bridge.transport.synth", side_effect=RuntimeError):
            while drain(self.s, self.bot):
                pass
        self.assertEqual(
            sum(x.kwargs["text"].count("word") for x in self.bot.call.call_args_list),
            5000,
        )


class Choices(BridgeCase):
    def test_latest(self):
        channels.accepted(self.s, self.a.job("j"), "u", 1)
        rows = [dict(id="pc", type="user")] + fixture()[1:]
        self.s.atomic(process, self.a, self.a.session("sid"), channels.get(self.s, "sid"), rows)
        a, b = self.rows()

        def click(row, mid, index):
            key = json.loads(row["body"])["reply_markup"]["inline_keyboard"][0][index][
                "callback_data"
            ]
            self.s.atomic(self.a.callback, dict(id="cb", message=dict(message_id=mid), data=key))

        for mid in (11, 12):
            self.s.atomic(self.s.receipt, self.s.claim(), dict(message_id=mid))
        self.s.atomic(self.s.recover)
        click(a, 11, 1)
        self.assertTrue(channels.get(self.s, "sid")["on"])
        click(b, 12, 1)
        self.assertFalse(channels.get(self.s, "sid")["on"])
        self.assertFalse(self.s.one("select 1 from outbox where method='deleteMessage'"))
        self.assertEqual(self.s.one("select count(*) from routes where sid='sid'")[0], 2)

    def test_receipt_order(self):
        channels.accepted(self.s, self.a.job("j"), "u", 1)
        self.s.atomic(
            process,
            self.a,
            self.a.session("sid"),
            channels.get(self.s, "sid"),
            [dict(id="new", type="user")] + fixture()[1:],
        )
        a, b = self.rows()
        self.s.atomic(self.s.receipt, b, dict(message_id=9))
        self.s.atomic(self.s.receipt, a, dict(message_id=8))
        self.assertEqual(self.s.get("choice:sid")["mid"], 9)


class Pickup(BridgeCase):
    def test_explicit_and_no_launch(self):
        from harness_bridge.pickup import attach

        request = dict(method="permission", id="q", params=dict(action="shell", resources=["x"]))
        result = (
            tuple(self.a.session("sid"))[:6],
            "b",
            ("b", "previous"),
            [request],
            "занято",
        )
        with (
            patch("harness_bridge.pickup.snapshot", return_value=result) as api,
            patch.object(self.a, "launch") as launch,
        ):
            attach(self.a, "opencode", "sid", str(ROOT))
            attach(self.a, "opencode", "sid", str(ROOT))
            api.assert_called_once()
            launch.assert_not_called()
        self.assertEqual(self.s.get("selected:opencode"), "sid")
        self.assertEqual(
            sum("previous" in json.loads(x["body"]).get("text", "") for x in self.rows()),
            1,
        )
        self.assertEqual(self.s.one("select count(*) from questions where state='waiting'")[0], 1)
        self.assertFalse(channels.publish(self.a, "sid", "b", "previous"))

    def test_order(self):
        from harness_bridge.pickup import recent

        source = [(x, "opencode", str(ROOT), "model", x, t) for x, t in [("A", 100), ("B", 80)]]

        def api(path, **params):
            if path == "session/active":
                return dict(data={})
            return dict(data=[dict(id="user", time=dict(created=20000 if "A/" in path else 60000))])

        with patch("harness_bridge.pickup.discover", return_value=source), patch("harness_bridge.pickup.oc", api):
            self.assertEqual(recent(self.s, "opencode")[1], "B")
            self.s.put("private:B", True)
            self.assertEqual(recent(self.s, "opencode")[1], "A")

    def test_no_client(self):
        with patch(
            "harness_bridge.pickup.recent",
            side_effect=[Offline(), (12, "sid", str(ROOT), "panel", "idle")],
        ):
            self.a.command("/pc", "", 10)
        text = json.loads(self.rows()[-1]["body"])["text"]
        self.assertIn("недоступен", text)
        self.assertIn("panel", text)


class Views(BridgeCase):
    def test_isolated_views(self):
        from harness_bridge import cards

        for key in ["connection:j", "delivery:7"]:
            self.a.say("Notice", route=dict(ui=key, sid="sid", job="j"))
        for mid in (10, 11):
            self.s.atomic(self.s.receipt, self.s.claim(), dict(message_id=mid))
        cards.end(self.s, "j")
        self.assertEqual(self.s.get("view:delivery:7")["mid"], 11)
        self.assertEqual(json.loads(self.s.claim()["body"])["message_id"], 10)
        self.assertIsNone(self.s.claim())

    def test_replaced(self):
        from harness_bridge import cards

        self.a.say("progress", route=dict(ui="progress:j"))
        old = self.s.claim()
        self.a.say("progress2", route=dict(ui="progress:j"))
        new = self.s.claim()
        self.s.atomic(self.s.receipt, new, dict(message_id=12))
        self.s.atomic(self.s.receipt, old, dict(message_id=11))
        self.assertEqual(json.loads(self.s.claim()["body"])["message_id"], 11)
        cards.end(self.s, "j")
        self.assertEqual(json.loads(self.s.claim()["body"])["message_id"], 12)


class Outage(BridgeCase):
    def test_backlog(self):
        from harness_bridge.transport import reconnect

        for sid in ("sid", "two", "three"):
            if sid != "sid":
                register(self.s, (sid, "opencode", str(ROOT), "model", sid, self.t))
            channels.set_channel(self.s, sid, True, owner=1)
        for i in reversed(range(15)):
            sid = ("sid", "two", "three")[i % 3]
            channels.publish(self.a, sid, str(i), f"answer {i}", source_at=self.t + i)
        self.t += 1800
        self.s.atomic(self.s.recover)
        self.s.atomic(reconnect, self.s)
        self.s.atomic(reconnect, self.s)
        self.bot.call.side_effect = [dict(message_id=500 + i) for i in range(15)]
        while drain(self.s, self.bot):
            pass
        self.assertEqual(self.bot.call.call_count, 15)
        for i, call in enumerate(self.bot.call.call_args_list):
            self.assertTrue(call.kwargs["disable_notification"])
            self.assertTrue(call.kwargs["text"].endswith("answer " + str(i)))
        self.assertFalse(self.s.claim())

    def test_six_pages(self):
        self.deliver("a", "word " * 4500)
        self.assertEqual(len(self.rows()), 6)
        self.bot.call.side_effect = [dict(message_id=19), NotSent("connect")] + [
            dict(message_id=n) for n in range(21, 26)
        ]
        self.assertTrue(drain(self.s, self.bot))
        self.assertFalse(drain(self.s, self.bot))
        self.t += 3
        self.s.atomic(self.s.recover)
        while drain(self.s, self.bot):
            pass
        self.assertEqual(self.bot.call.call_count, 7)
        self.assertEqual([x["state"] for x in self.rows()], ["sent"] * 6)

    def test_other_job_while_unknown(self):
        self.deliver("a", "word " * 4500)
        self.deliver("b", "other")
        self.bot.call.side_effect = [
            dict(message_id=10),
            Offline("network"),
            dict(message_id=11),
        ]
        for _ in range(3):
            drain(self.s, self.bot)
        self.assertTrue(self.bot.call.call_args.kwargs["text"].endswith("other"))
        self.assertFalse(self.s.claim())
        self.a.more("repeat_result", 2)
        self.assertEqual(self.s.claim()["id"], 2)

    def test_voice_and_document(self):
        self.s.put("voice", "both")
        self.deliver("a", "answer")
        from pathlib import Path
        import hashlib

        f = Path(__file__).parent / "qa/qa.txt"
        self.s.send(
            "sendDocument",
            dict(sid="sid", series="D", owner=1, result=True),
            _path=str(f),
            _base=str(ROOT),
            _digest=hashlib.sha256(f.read_bytes()).hexdigest(),
        )

        def synthetic(text, speaker, path):
            path.write_bytes(b"synthetic")

        with (
            patch("harness_bridge.transport.synth", synthetic),
            patch(
                "harness_bridge.transport.upload",
                side_effect=[
                    Offline("network"),
                    NotSent("connect"),
                    dict(message_id=33),
                ],
            ),
        ):
            drain(self.s, self.bot)
            drain(self.s, self.bot)
            self.t += 3
            drain(self.s, self.bot)
        self.assertEqual([r["state"] for r in self.rows()], ["unknown", "sent"])
        self.assertFalse(self.s.claim())

    def test_closed_question_during_outage(self):
        self.s.sql("update jobs set state='running' where id='j'")
        for rid in (1, 2):
            self.a.ask("j", dict(method="permission", id=rid, params=dict(action="shell")))
        self.a.event("j", "closed", dict(ids=[1]))
        self.bot.call.return_value = dict(message_id=77)
        from harness_bridge.transport import reconnect

        reconnect(self.s)
        while drain(self.s, self.bot):
            pass
        sent = [r for r in self.bot.call.call_args_list if r.args[0] == "sendMessage"]
        self.assertEqual(len(sent), 1)
        self.assertFalse(sent[0].kwargs.get("disable_notification"))


class Review(BridgeCase):
    def test_codex_unknown_input(self):
        from harness_bridge.codex_feed import ingest

        self.s.sql("update sessions set h='codex'")
        self.s.sql("update jobs set h='codex'")
        channels.accepted(self.s, self.a.job("j"), "u", 1)
        turn = dict(
            id="new",
            status="completed",
            completedAt=2,
            items=[
                dict(id="1", type="userMessage"),
                dict(id="2", type="agentMessage", text="result", phase="final_answer"),
            ],
        )
        ingest(self.a, self.a.session("sid"), channels.get(self.s, "sid"), [turn])
        self.assertTrue(json.loads(self.rows()[0]["route"])["choice"])

    def test_migration(self):
        from harness_bridge.pickup import review_previous

        self.s.put("selected:opencode", "sid")
        result = (tuple(self.a.session("sid"))[:6], "b", ("b", "ready"), [], "проверка")
        with (
            patch("harness_bridge.pickup.snapshot", return_value=result),
            patch("harness_bridge.session_feed.newer", return_value=fixture()[1:]),
        ):
            review_previous(self.a, "opencode", "sid")
            self.assertIn("1 ответ", json.loads(self.rows()[0]["body"])["text"])
            self.assertFalse(self.s.get("channel:sid"))
            review_previous(self.a, "opencode", "sid", ["b"])
            self.assertIn("ready", json.loads(self.rows()[-1]["body"])["text"])

    def test_empty_menu_registration(self):
        from harness_bridge.register import extend_menu

        class B:
            owner = 1
            base = []

            def verify(self):
                pass

            def call(self, k, **a):
                if k == "getChatMenuButton":
                    return dict(type="commands")
                if k == "setMyCommands":
                    self.base = a["commands"]
                if k == "getMyCommands":
                    return self.base

        bot = B()
        self.assertEqual(
            extend_menu(bot),
            [
                "new",
                "chats",
                "voice",
                "access",
                "status",
                "clear",
                "more",
                "menu",
                "help",
                "goal",
                "actions",
                "stop",
                "revoke",
            ],
        )
        self.assertEqual(
            extend_menu(bot),
            [
                "new",
                "chats",
                "voice",
                "access",
                "status",
                "clear",
                "more",
                "menu",
                "help",
                "goal",
                "actions",
                "stop",
                "revoke",
            ],
        )
