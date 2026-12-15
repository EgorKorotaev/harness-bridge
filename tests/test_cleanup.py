import json
from unittest.mock import patch
from tests.test_store import Case, message
from harness_bridge.catalog import ROOT, register
from harness_bridge.cleanup import candidates
from harness_bridge.stats import App


class Conversation(Case):
    def setUp(self):
        super().setUp()
        self.app = App(self.s, 1)
        self.app.receive([])
        self.s.put("owner", 1)
        for sid in ("A", "B"):
            register(self.s, (sid, "codex", str(ROOT), "model", sid, self.t))
        self.s.put("selected:codex", "A")
        self.s.sql("insert into routes(mid,sid) values(900,\x27A\x27)")

    def feed(self, i, text, ref=None, **extra):
        if ref:
            extra["reply_to_message"] = message(ref)["message"]
        self.app.receive([message(i, text, **extra)])
        with patch.object(self.app, "launch"):
            self.app.pump()

    def job(self, i):
        return self.s.one("select * from jobs where mid=?", i)

    def test_inherit_and_wait(self):
        self.feed(1, "first", 900)
        self.s.sql("update jobs set state='running',turn='original'")
        self.s.put("selected:codex", "B")
        self.feed(2, "also", 1)
        self.feed(3, "another", 2)
        self.assertEqual(self.job(1)["state"], "running")
        self.assertEqual(self.job(1)["turn"], "original")
        for i in (2, 3):
            self.assertEqual(self.job(i)["state"], "queued")
            self.assertEqual(self.job(i)["sid"], "A")
        self.app.event(self.job(1)["id"], "end", dict(status="completed", text="first answer"))
        self.assertTrue(self.s.get("result:" + self.job(1)["id"]))
        self.assertEqual(self.job(2)["state"], "ready")
        self.assertEqual(self.job(3)["state"], "queued")
        self.assertEqual(self.s.get("selected:codex"), "B")
        self.s.atomic(self.s.recover)
        self.feed(4, "later", 1)
        self.assertEqual(self.job(4)["sid"], "A")

    def test_failed_chain(self):
        for i in [1, 2, 3, 4, 5]:
            self.feed(i, "root" if i == 1 else "follow", {1: 900, 2: 1, 3: 2, 4: 2, 5: 4}.get(i))
        self.s.sql("update jobs set state='running' where mid=1")
        self.s.sql("insert into jobs(id,mid,sid,state,body) values('other',6,'A','queued','{}')")
        self.s.sql("insert into jobs(id,mid,sid,state,body) values('B',7,'B','queued','{}')")
        self.app.event(self.job(1)["id"], "end", dict(status="failed"))
        failed = [
            b["message_id"]
            for r in self.s.sql("select body from outbox where method='setMessageReaction'")
            if (b := json.loads(r[0]))["reaction"][0]["emoji"] == "🤯"
        ]
        self.assertEqual(failed, [1, 2, 3, 4, 5])
        self.assertTrue(all(self.job(i)["state"] == "held" for i in range(2, 6)))
        self.assertEqual(self.job(6)["state"], "ready")
        self.assertEqual(self.job(7)["state"], "queued")

    def test_interrupted_chain(self):
        self.feed(1, "first", 900)
        self.feed(2, "second", 1)
        self.feed(3, "third", 2)
        self.s.sql("update jobs set state='stopping' where mid=1")
        self.app.event(self.job(1)["id"], "end", dict(status="interrupted"))
        self.assertEqual(self.job(2)["state"], "held")
        self.assertEqual(self.job(3)["state"], "held")
        self.assertEqual(
            json.loads(self.s.one("select body from outbox order by id desc")[0])["reaction"][0][
                "emoji"
            ],
            "🤯",
        )

    def test_notes_and_conflicts(self):
        self.feed(1, "note")
        self.feed(2, "more", 1)
        self.feed(3, "/codex test")
        self.feed(4, "/opencode other", 3)
        self.feed(5, "forward", 3, forward_origin={})
        self.assertFalse(self.job(4))
        self.assertEqual([r[0] for r in self.s.sql("select id from notes order by id")], [1, 2, 5])

    def exchange(self, i, sid="A", archived=True):
        self.app.receive([message(i, "/codex qa")])
        self.s.sql("update inbox set state='done' where id=?", i)
        j = "j" + str(i)
        self.s.sql("insert into jobs(id,mid,sid,h,state) values(?,?,?,'codex','done')", j, i, sid)
        if archived:
            self.s.put("result:" + j, ["qa", "speech", {}])
        for method in ("sendVoice", "sendMessage"):
            self.s.send(method, dict(sid=sid, job=j))
        for mid in (i + 1, i + 2):
            row = self.s.claim()
            self.s.atomic(self.s.receipt, row, dict(message_id=mid))

    def pending(self):
        return sorted(
            json.loads(r[0])["message_id"]
            for r in self.s.sql(
                "select body from outbox where method='deleteMessage' and state='ready'"
            )
        )

    def test_explicit_finish_scoped(self):
        self.exchange(10)
        self.exchange(20, "B")
        self.permission(30, method="async/requestUserInput")
        self.permission(31, state="waiting")
        self.permission(32, job="j20")
        for i, parent, text in [
            (33, 30, "yes"),
            (34, 30, "note"),
            (35, 11, "/goal qa"),
            (36, 11, "/new"),
            (37, 21, "/goal other"),
        ]:
            self.app.receive([message(i, text, reply_to_message=message(parent)["message"])])
        self.s.sql("update inbox set state='done'")
        self.s.sql("insert into notes(id) values(34)")
        self.s.put("auto_clean:A", False)
        self.app.action("ui_end", "A", "clear")
        self.assertEqual(self.pending(), [10, 11, 12, 30, 33, 35])
        self.app.close_chat("A")
        self.assertEqual(self.pending(), [10, 11, 12, 30, 33, 35])
        self.assertTrue(self.s.get("result:j10"))
        self.assertTrue(self.s.one("select 1 from notes where id=34"))

    def test_finish_late_receipt_after_reconnect(self):
        self.exchange(10)
        self.s.send("sendVoice", {"sid": "A", "job": "j10"})
        late = self.s.claim()
        self.app.close_chat("A")
        self.s.put("ended:A", False)
        self.s.atomic(self.s.receipt, late, {"message_id": 15})
        self.assertEqual(self.pending(), [10, 11, 12, 15])
        while self.pending():
            self.s.atomic(self.s.receipt, self.s.claim(), True)
        self.exchange(20)
        self.assertFalse(self.pending())

    def test_stale_stop_does_not_clear(self):
        self.exchange(10)
        for action in ([], ["stop", ["j10", 1, None]], ["stop_clear", ["j10", 1, None]]):
            self.app.action("ui_end", "A", *action)
            self.assertFalse(self.s.get("ended:A"))
            self.assertFalse(self.pending())

    def test_downloads_and_unresolved(self):
        self.exchange(10)
        self.s.sql("update jobs set state='interrupted' where id='j10'")
        self.s.send("sendDocument", {"sid": "A", "result": True, "initiative": True})
        self.s.atomic(self.s.receipt, self.s.claim(), {"message_id": 30})
        self.app.close_chat("A")
        self.assertEqual(self.pending(), [30])

    def test_close_retries_network_error(self):
        from unittest.mock import Mock

        from harness_bridge.clients import Offline
        from harness_bridge.transport import drain

        self.exchange(10)
        self.app.close_chat("A")
        bot = Mock(owner=1)
        bot.call.side_effect = [Offline("deleteMessage network"), True, True, True]
        for _ in range(4):
            drain(self.s, bot)
        self.assertEqual(bot.call.call_count, 4)
        self.assertEqual(
            self.s.one("select count(*) from outbox where method='deleteMessage' and state='sent'")[
                0
            ],
            3,
        )

    def test_switch_pc_keeps_history(self):
        self.exchange(10)
        self.app.action("ui_end", "A", "pc")
        self.assertTrue(self.s.get("ended:A"))
        self.assertEqual(self.pending(), [])

    def test_manual_scoped_and_frozen(self):
        for i in (10, 20, 30):
            self.exchange(i)
        self.exchange(40, "B")
        self.exchange(50, archived=False)
        self.s.sql("insert into routes(mid,sid,job,question) values(13,'A','j10','question')")
        self.app.note(14, dict(text="memo", files=[]), quiet=True)
        self.assertEqual(self.pending(), [])
        ids = candidates(self.s, "A", 1, 2)
        self.assertEqual(sorted(ids), [10, 11, 12])
        self.assertFalse(candidates(self.s, "A", 2, 0))
        self.app.more("clean_preview", "A", "two")
        action = json.loads(self.s.one("select action from buttons order by rowid")[0])
        self.assertEqual(self.pending(), [])
        self.app.action(*action)
        self.assertEqual(self.pending(), [10, 11, 12])
        self.assertTrue(self.s.get("result:j10"))
        self.assertEqual(len(candidates(self.s, "A", 1, 0)), 6)

    def test_changed_history(self):
        self.exchange(10)
        ids = candidates(self.s, "A", 1, 0)
        self.exchange(20)
        self.app.more("clean_confirm", "A", "all", ids)
        self.assertEqual(self.pending(), [])

    def test_previews_retire_with_exchange(self):
        s = self.s
        self.exchange(10)
        s.sql("update jobs set state='running' where mid=10")
        for i in range(3):
            s.send("sendMessage", dict(owner=1, sid="A", preview=i + 1), text="sample")
        s.send("sendMessage", dict(sid="A", initiative=True), text="separate")
        s.sql("update jobs set state='done' where mid=10")
        for mid in (13, 14, 15, 16):
            s.atomic(s.receipt, s.claim(), dict(message_id=mid))
        s.put("auto_clean:A", 1)
        self.exchange(20)
        self.assertEqual(self.pending(), [])
        self.exchange(30)
        self.assertEqual(self.pending(), [10, 11, 12, 13, 14, 15])

    def test_interrupted_exchange_with_lost_permission(self):
        s = self.s
        self.exchange(10)
        s.event("end", "A", job="j10", status="interrupted")
        for mid, parent, state in [
            (13, 10, "held"),
            (14, 13, "held"),
            (15, None, "steered"),
            (16, None, "held"),
            (17, 10, "queued"),
            (18, 10, "held"),
        ]:
            m = message(mid)
            if parent:
                m["message"]["reply_to_message"] = message(parent)["message"]
            self.app.receive([m])
            s.sql("update inbox set state='done' where id=?", mid)
            s.sql(
                "insert into jobs(id,sid,mid,state,turn) values(?,'A',?,?,?)",
                str(mid),
                mid,
                state,
                "j10" if state == "steered" else None,
            )
            if mid in (13, 14, 16, 17):
                self.app.react(mid, "🤯")
        s.send("sendMessage", dict(sid="A", job="j10", question="unknown"))
        s.sql("update outbox set state='unknown' where state='ready'")
        self.exchange(20)
        self.exchange(30)
        self.assertEqual(sorted(candidates(s, "A", 1, 2)), [10, 11, 12, 13, 14, 15])
        s.send("sendVoice", dict(sid="A", job="j10"))
        self.assertEqual(candidates(s, "A", 1, 2), [])

    def test_auto_disabled_until_confirmed(self):
        self.exchange(10)
        self.exchange(20)
        self.app.more("clean_confirm", "A", "auto", [])
        while self.s.claim():
            pass
        self.exchange(30)
        self.assertEqual(self.pending(), [10, 11, 12])
        self.app.more("clean_off", "A")
        self.assertFalse(self.s.get("auto_clean:A"))
        self.assertEqual(self.pending(), [])

    def permission(self, mid, job="j10", sid="A", state="expired", method="permission"):
        q = "q" + str(mid)
        self.s.sql(
            "insert into questions values(?,?,?,?,?)",
            q,
            job,
            sid,
            json.dumps([dict(id=mid, method=method), {}]),
            state,
        )
        self.s.sql("insert into routes(mid,sid,job,question) values(?,?,?,?)", mid, sid, job, q)

    def test_past_preview_and_cleanup(self):
        self.exchange(10)
        self.exchange(20, "B")
        self.s.put("selected:codex", "B")
        self.s.put("archived:A", True)
        self.permission(13)
        self.permission(14, method="form")
        self.permission(15, state="waiting")
        self.permission(16, job="j20")
        self.s.sql("update jobs set state='stopped' where id='j10'")
        self.app.command("/clear", "codex", 99)

        def click(op):
            action = self.s.one(
                "select action from buttons where json_extract(action,'$[0]')=? order by rowid desc",
                op,
            )
            self.app.action(*json.loads(action[0]))

        click("past_list")
        click("past_preview")
        self.assertEqual(self.pending(), [])
        click("past_confirm")
        self.assertEqual(self.pending(), [10, 11, 12, 13])
        self.assertEqual(self.s.get("selected:codex"), "B")
        self.assertTrue(self.s.get("result:j10"))
        self.assertEqual(candidates(self.s, "A", 1, 0), [])

    def test_past_requires_same_snapshot(self):
        from harness_bridge.cleanup import old_candidates

        self.exchange(10)
        self.s.put("selected:codex", None)
        ids = old_candidates(self.s, "A", 1)
        self.assertTrue(ids)
        self.permission(13)
        self.app.more("past_confirm", "codex", 0, "A", ids)
        self.assertFalse(self.pending())
        self.assertFalse(old_candidates(self.s, "A", 2))
        ids = old_candidates(self.s, "A", 1)
        self.s.put("selected:codex", "A")
        self.app.more("past_confirm", "codex", 0, "A", ids)
        self.assertFalse(self.pending())
        self.s.sql("insert into jobs(id,sid,state) values('more','A','unknown')")
        self.assertFalse(old_candidates(self.s, "A", 1))
        self.s.sql("update jobs set state='running' where id='more'")
        self.assertFalse(old_candidates(self.s, "A", 1))

    def test_confirmed_close_only(self):
        self.exchange(10)
        self.s.sql(
            "update jobs set state='running',body=? where id='j10'", json.dumps(dict(text="qa"))
        )
        self.permission(13, state="waiting")
        self.permission(14, state="waiting")
        self.permission(15, state="waiting", method="form")
        self.app.event("j10", "closed", dict(ids=[13]))
        self.app.event("j10", "closed", dict(ids=[13]))
        self.assertEqual(self.pending(), [13])
        self.assertEqual(self.s.one("select state from questions where id='q14'")[0], "waiting")
        self.app.event("j10", "end", dict(status="interrupted"))
        self.assertEqual(self.pending(), [13, 14])

    def test_no_deletion_on_disconnect(self):
        self.exchange(10)
        self.s.sql("update jobs set state='running',h='opencode' where id='j10'")
        self.permission(13, state="waiting")
        self.app.event("j10", "error", dict(uncertain=True, reason="offline"))
        self.assertFalse(self.pending())
        self.assertNotIn(13, candidates(self.s, "A", 1, 0))

    def test_late_permission_delivery(self):
        from harness_bridge.cleanup import close_permissions

        self.exchange(10)
        self.s.sql(
            "insert into questions values('q','j10','A',?,'waiting')",
            json.dumps([dict(id=3, method="permission"), {}]),
        )
        for _ in range(2):
            self.s.send("sendMessage", dict(owner=1, sid="A", job="j10", question="q"))
        row = self.s.claim()
        close_permissions(self.s, 1, "j10")
        self.assertIsNone(self.s.claim())
        self.s.atomic(self.s.receipt, row, dict(message_id=15))
        self.assertEqual(self.pending(), [15])
