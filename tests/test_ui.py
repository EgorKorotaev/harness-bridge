import json
import queue
from pathlib import Path
from unittest.mock import patch

from harness_bridge import artifacts
from harness_bridge import channels
from harness_bridge import cleanup
from harness_bridge import dialogs
from harness_bridge.adapters import Turn
from harness_bridge.catalog import ROOT, register
from harness_bridge.dialog_state import activity, badge, touch
from harness_bridge.output import header
from harness_bridge.stats import App
from harness_bridge.system_paths import path_key
from tests.test_store import Case, message, SOURCE_DIR, FIXTURE_LINK


class UI(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.s.put("voice", "text")
        self.a = App(self.s, 1)
        self.a.receive([])
        for sid, h in (("x", "codex"), ("y", "opencode"), ("z", "codex")):
            register(self.s, (sid, h, str(ROOT), "provider/model · high", "Dialog " + sid, self.t))
        self.s.sql("insert into routes(mid,sid) values(81,'x'),(82,'y'),(83,'z')")
        mock = patch("harness_bridge.catalog.models", return_value=[("provider/model", ["high", "low"])])
        mock.start()
        self.addCleanup(mock.stop)
        self.i = 0

    def msg(self, text, ref=None, **extra):
        self.i += 1
        if ref:
            extra["reply_to_message"] = message(ref)["message"]
        self.a.receive([message(self.i, text, date=self.t, **extra)])
        with patch.object(self.a, "launch"):
            self.a.pump()
        self.assertEqual(self.s.one("select state from inbox where id=?", self.i)[0], "done")

    def out(self, mid=101):
        while row := self.s.claim():
            ismsg = row["method"] in ("sendMessage", "editMessageText")
            self.s.atomic(self.s.receipt, row, {"message_id": mid} if ismsg else True)
            if ismsg:
                return json.loads(row["body"])
        self.fail("no output")

    def tap(self, body, contains, mid=101):
        b = next(
            b
            for row in body["reply_markup"]["inline_keyboard"]
            for b in row
            if contains in b["text"]
        )
        self.s.atomic(
            self.a.callback,
            {"message": {"message_id": mid}, "id": str(mid), "data": b["callback_data"]},
        )

    def test_dismiss_in_place(self):
        for i in range(12):
            self.s.sql(
                """insert into jobs(id,at,h,sid,body,state,updated,stage)
                values(?,?,'codex','x',?,?,2000,'')""",
                str(i),
                i,
                json.dumps({"text": f"job-{i}"}),
                "held" if i % 2 else "interrupted",
            )
        self.msg("/status")
        self.tap(self.out(), "Требуется решение · 12")
        for i in reversed(range(12)):
            body = self.out()
            self.assertEqual(body["message_id"], 101)
            self.assertIn(f"решение · {i + 1}\n", body["text"])
            self.assertIn(f"job-{i}", body["text"])
            buttons = body["reply_markup"]["inline_keyboard"][0]
            expected = ["📤 Отправить 1"] if i % 2 else []
            self.assertEqual([b["text"] for b in buttons], expected + ["🗑️ Снять 1"])
            self.tap(body, "🗑️ Снять 1")
            self.assertEqual(self.a.job(str(i))["state"], "cancelled")
        empty = self.out()
        self.assertIn("Список пуст", empty["text"])
        self.tap(empty, "Статус")
        self.assertNotIn("Требуется решение", str(self.out()))
        self.assertFalse(
            self.s.one(
                "select 1 from outbox where method='deleteMessage' and json_extract(body,'$.message_id')=101"
            )
        )

    def test_review_can_reach_held_after_unknown(self):
        for i in range(11):
            self.s.sql(
                """insert into jobs(id,at,h,sid,body,state,updated,stage)
                values(?,?,'opencode','y','{}',?,2000,'')""",
                str(i),
                i,
                "unknown" if i else "held",
            )
        self.a.review()
        self.tap(self.out(), "Дальше")
        self.tap(self.out(), "Снять 11")
        body = self.out()
        self.assertIn("решение · 10", body["text"])
        self.assertIn("🔍 Проверить 1", str(body))
        self.assertEqual(self.a.job("0")["state"], "cancelled")
        self.assertEqual(self.a.job("1")["state"], "unknown")

    def test_chats_reply_targets_both_clients(self):
        for mid, sid in ((81, "x"), (82, "y")):
            self.msg("/chats", mid)
            settings = self.out(100 + mid)
            self.assertIn("Dialog " + sid, settings["text"])
            self.assertIn("Базовый", str(settings["reply_markup"]))
            self.assertFalse(self.s.get("channel:" + sid))
        self.msg("/chats")
        self.assertIn("Диалоги", self.out(200)["text"])
        self.msg("note")
        self.msg("/chats", 4)
        self.assertIn("Заметка", self.out(201)["text"])
        self.assertFalse(self.s.one("select 1 from jobs"))
        self.s.put("private:y", True)
        self.msg("/chats", 82)
        self.assertIn("недоступен", self.out(202)["text"])

    def test_chats_reply_to_own_job(self):
        for mid, sid in ((201, "x"), (202, "y")):
            self.s.sql("insert into jobs(id,sid,state,mid) values(?,?,'done',?)", sid, sid, mid)
            self.msg("/chats", mid)
            row = self.out(100 + mid)
            self.assertIn("Dialog " + sid, row["text"])
            self.assertIn("Базовый", str(row["reply_markup"]))
            self.assertFalse(self.s.get("channel:" + sid))

    def test_explicit_chat(self):
        self.s.put("next", {"sid": "x", "h": "codex", "expires": self.t + 900})
        self.msg("note")
        self.msg("/opencode no")
        self.msg("/codex no")
        self.assertIsNone(self.s.one("select 1 from jobs"))
        self.assertTrue(self.s.one("select 1 from notes where id=1"))
        self.msg("work", 81)
        self.assertEqual(self.s.one("select sid from jobs")[0], "x")

    def test_reply_new_no_grant_and_cover(self):
        self.s.sql("update sessions set mode='full' where sid='x'")
        self.msg("/new", 81)
        body = self.out()
        child = self.s.one("select sid from routes where mid=101")[0]
        self.assertTrue(child.startswith("new-"))
        self.assertEqual(self.a.session(child)["mode"], "base")
        self.tap(body, "Настройки")
        self.assertIn("Базовый", str(self.out(102)))
        self.msg("write", 101)
        self.assertEqual(self.s.one("select sid from jobs")[0], child)
        self.assertIsNone(
            self.s.one(
                "select 1 from outbox where method='deleteMessage' and json_extract(body,'$.message_id')=101"
            )
        )
        code = badge(self.s, child)
        self.a.bind(child, "real", "model", "workspaceWrite")
        self.assertEqual(badge(self.s, "real"), code)

    def test_draft_confirmation(self):
        touch(self.s, "x", False)
        self.msg("/new")
        self.tap(self.out(), "Codex")
        self.tap(self.out(), "Базовый")
        self.tap(self.out(), "Полный")
        self.tap(self.out(), "Создать")
        warning = self.out()
        self.assertIn("ответственность", warning["text"])
        self.tap(warning, "К настройкам")
        self.tap(self.out(), "Базовый")
        self.tap(self.out(), "Создать")
        self.assertIsNone(self.s.get("draft:codex"))
        self.assertIn("Ответь", self.out(102)["text"])

    def test_draft_expiry_and_stale_confirm(self):
        touch(self.s, "x", False)
        self.msg("/new")
        self.tap(self.out(), "Codex")
        body = self.out()
        self.t += 905
        self.tap(body, "Создать")
        self.assertIn("Проверь", self.out(102)["text"])
        self.assertFalse(self.s.one("select 1 from sessions where sid like 'new-%'"))

    def test_no_preview_touch(self):
        self.msg("/find Dialog y")
        with patch("harness_bridge.catalog.latest_message", return_value=("assistant", "**Готово**")):
            self.tap(self.out(), "1")
        self.assertIn("<b>Готово</b>", self.out()["text"])
        self.assertFalse(self.s.get("channel:y"))
        self.assertFalse(self.s.get("touch:y"))
        self.assertFalse(self.s.get("badge:y"))

    def test_order_and_limits(self):
        for i in range(10):
            sid = "oc" + str(i)
            register(self.s, (sid, "opencode", str(ROOT), "model", "old", i))
            if i < 6:
                touch(self.s, sid, False)
            self.t += 1000
        self.assertEqual(len(dialogs.menu_rows(self.s, "main", "")), 3)
        pc = dialogs.menu_rows(self.s, "pc", "")
        self.assertEqual(len([r for _, r in pc if r["h"] == "opencode"]), 3)
        self.assertTrue(
            {r["sid"] for _, r in pc}.isdisjoint(
                r["sid"] for _, r in dialogs.menu_rows(self.s, "main", "")
            )
        )
        self.assertEqual(len(dialogs.menu_rows(self.s, "find", "oc")), 10)

    def test_timer(self):
        touch(self.s, "x")
        self.t += 2000
        self.assertTrue(activity(self.s, "x"))
        self.s.sql("insert into jobs(id,sid,state) values('j','x','done')")
        self.s.send("sendMessage", {"job": "j", "sid": "x", "result": True}, text="answer")
        self.out()
        self.t += 899
        self.assertTrue(activity(self.s, "x"))
        self.t += 1
        self.assertFalse(activity(self.s, "x"))

    def test_note_voice(self):
        self.msg("", voice={"file_id": "f", "file_size": 33})
        self.msg("/chats задача", 1)
        with patch("harness_bridge.catalog.latest_message", return_value=None):
            self.a.action("note_send", "x", 1, 2, "задача")
        job = self.s.one("select * from jobs where sid='x'")
        with patch("harness_bridge.media.download", return_value=Path("voice.ogg")):
            text, files = self.a.prepare(job)
        self.assertIn("задача", text)
        self.assertEqual(files, [Path("voice.ogg")])

    def running(self):
        self.s.sql(
            """insert into jobs values('j',10,81,'x','codex','running','{"text":"work","files":[]}','turn',1,null)"""
        )
        self.a.live["j"] = Turn(self.a.session("x"), queue.Queue())

    def test_stop_pause_and_continue(self):
        self.running()
        self.msg("later", 81)
        row = self.s.one("select id from jobs where state='queued'")
        self.a.edit_queued(row[0], {"text": "updated"})
        self.msg("/stop", 81)
        self.a.event("j", "end", {"status": "interrupted"})
        self.assertEqual(self.a.job(row[0])["state"], "queued")
        self.assertEqual(json.loads(self.a.job(row[0])["body"])["text"], "updated")
        self.a.queue_op("x", "resume")
        self.assertEqual(self.a.job(row[0])["state"], "ready")

    def test_freshness_stop(self):
        self.running()
        self.a.queue_op("x", "stop", "previous")
        self.a.queue_op("z", "stop")
        self.assertFalse(self.s.get("paused_queue:z"))
        self.assertFalse(self.a.live["j"].stopped)

    def test_revoke_pause(self):
        self.s.sql("update sessions set mode='full'")
        self.running()
        self.msg("/revoke", 81)
        self.assertEqual(self.a.session("x")["mode"], "base")
        self.assertEqual(self.a.session("y")["mode"], "full")
        self.assertTrue(self.s.get("paused_queue:x"))
        self.assertTrue(self.a.live["j"].stopped)
        self.msg("/revoke")
        self.assertEqual(self.a.session("y")["mode"], "base")

    def test_files(self):
        self.s.sql("insert into jobs(id,sid,h,state,body) values('j','x','codex','done','{}')")
        self.a.deliver(self.a.job("j"), f"[проверка]({FIXTURE_LINK})", {}, True)
        msg = self.out()
        self.assertIn("qa.txt", str(msg["reply_markup"]))
        self.s.put("private:" + path_key(SOURCE_DIR), True)
        self.tap(msg, "qa.txt")
        self.assertFalse(self.s.one("select 1 from outbox where method='sendDocument'"))
        self.assertRaises(ValueError, artifacts.resolve, ROOT, "../outside.txt")

    def test_header_and_unique(self):
        codes = {badge(self.s, str(i), True) for i in range(100)}
        self.assertEqual(len(codes), 100)
        t = header(self.a.session("x"), {"window": {"measured": 210000, "limit": 256000}})
        self.assertIn("🟡 210k · 82%", t)
        self.assertNotIn("занято", t)
        self.assertIn("<blockquote expandable>", t)

    def test_voice_retains_files_and_discards_transcript(self):
        self.s.put("voice", "voice")
        self.s.sql("insert into jobs(id,sid,h,state,body) values('j','x','codex','done','{}')")
        self.a.deliver(
            self.a.job("j"), f"[проверка]({FIXTURE_LINK})<voice>Готово</voice>", {}, True
        )
        row = self.s.claim()
        self.assertEqual(row["method"], "sendVoice")
        body = json.loads(row["body"])
        self.assertIn("qa.txt", str(body["reply_markup"]))
        self.assertNotIn("Полный текст", str(body))
        self.s.atomic(self.s.receipt, row, dict(message_id=211))
        self.assertEqual(self.s.one("select body from outbox where id=?", row["id"])[0], "{}")
        self.assertTrue(self.s.one("select 1 from buttons where mid=211"))

    def test_markdown_balanced_file_targets(self):
        self.assertEqual(
            list(artifacts.destinations("[f](<Reports (1)/part (v2).txt>) [x](a.md)")),
            ["Reports%20(1)/part%20(v2).txt", "a.md"],
        )
        self.assertEqual(
            list(artifacts.destinations('[f](<report (draft.txt>) [x](a.md "Title") `[c](b.md)`')),
            ["report%20(draft.txt", "a.md"],
        )
        self.assertFalse(list(artifacts.destinations("[f](a (1)")))
        self.assertRaises(ValueError, artifacts.resolve, ROOT, "%2e%2e/sibling")
        self.assertRaises(ValueError, artifacts.resolve, ROOT, "%2f%2fother/shared")

    def test_manual_clean_change(self):
        self.s.put("global_clean", 1)
        self.s.put("auto_clean:x", False)
        with patch("harness_bridge.cleanup.enqueue") as en:
            cleanup.apply_auto(self.s, "x")
            en.assert_not_called()
            cleanup.apply_auto(self.s, "z")
            en.assert_called_once()

    def test_ending(self):
        channels.set_channel(self.s, "x", True, owner=1)
        self.running()
        self.a.end_chat("x", "pc", ["j", 1, None])
        self.a.event("j", "started", {"turn": "late"})
        self.assertFalse(channels.get(self.s, "x")["on"])

    def test_draft_survives_restart_without_grant(self):
        touch(self.s, "x", False)
        self.msg("/new")
        self.tap(self.out(), "Codex")
        self.tap(self.out(), "Базовый")
        self.tap(self.out(), "Полный")
        self.tap(self.out(), "Создать")
        confirm = self.out()
        self.s.atomic(self.s.recover, 1)
        self.tap(confirm, "Да, предоставить")
        self.assertIn("Проверь", self.out()["text"])
        self.assertFalse(self.s.one("select 1 from sessions where mode='full'"))

    def test_override_on_reply_without_mutating_source(self):
        self.s.put("voice:x", "mirror")
        self.s.put("auto_clean:x", 1)
        self.s.put("draft:codex", {"rev": "draft"})
        self.msg("/new", 81)
        self.out()
        sid = self.s.one("select sid from sessions where sid like 'new-%'")[0]
        self.assertEqual(self.s.get("voice:" + sid), "mirror")
        self.assertEqual(self.s.get("auto_clean:" + sid), 1)
        self.assertEqual(self.s.get("draft:codex"), {"rev": "draft"})

    def test_explicit_preview_reply_promotes_card(self):
        self.msg("/find Dialog y")
        with patch("harness_bridge.catalog.latest_message", return_value=("assistant", "Ready")):
            self.tap(self.out(), "1")
        self.out()
        self.msg("go", 101)
        self.assertEqual(self.s.get("cover:101"), "y")
        self.assertNotIn(101, self.s.get("cards:1"))
        self.assertEqual(self.s.one("select sid from jobs")[0], "y")

    def test_old_commands_inert(self):
        for cmd in (
            "codex",
            "opencode",
            "queue",
            "edit",
            "file",
            "save",
            "cancel",
            "commands",
            "recovery",
        ):
            self.msg("/" + cmd + " arg")
        self.assertFalse(self.s.one("select 1 from jobs"))
        self.assertFalse(self.s.one("select 1 from outbox where method='sendDocument'"))

    def test_remote_busy_autoqueues(self):
        self.s.sql("insert into jobs values('j',10,82,'y','opencode','running','{}',null,1,null)")
        self.a.event("j", "remote_busy", {"marker": "m"})
        self.assertEqual(self.a.job("j")["state"], "queued")
        self.assertEqual(self.a.job("j")["turn"], "local")
        self.assertIn("В очереди", self.out()["text"])
        self.a.queue_op("y", "remote_interrupt", "j", "other")
        self.assertEqual(self.a.job("j")["state"], "queued")

    def test_steer_and_replace_pause(self):
        self.running()
        self.msg("clarify", 81)
        ident = self.s.one("select id from jobs where state='queued'")[0]
        self.a.queue_op("x", "steer", ident, "j")
        self.assertEqual(self.a.live["j"].commands.get_nowait(), ("steer", "clarify"))
        self.msg("replacement", 81)
        new = self.s.one("select id from jobs where state='queued'")[0]
        self.a.queue_op("x", "replace", new, "j")
        self.a.pause_queue("x")
        self.a.event("j", "end", {"status": "interrupted"})
        self.assertEqual(self.a.job(new)["state"], "queued")

    def test_history_pages(self):
        with patch(
            "harness_bridge.drivers.read",
            return_value=[dict(id="m", at=12, role="assistant", body="abcdefgh " * 1000)],
        ):
            dialogs.history(self.a, "x", 0)
        body = self.out()
        self.assertIn("Страница ›", str(body))
        self.assertIn("[1/", body["text"])

    def test_end_from_chats_removes_cover(self):
        self.msg("/new", 81)
        self.out()
        self.msg("/chats")
        self.tap(self.out(102), "1", 102)
        self.tap(self.out(102), "Завершить и очистить", 102)
        self.assertTrue(self.s.get("ended:" + self.s.get("cover:101")))
        self.assertTrue(
            self.s.one(
                "select 1 from outbox where method='deleteMessage' and json_extract(body,'$.message_id')=101"
            )
        )

    def test_cover_cleanup(self):
        self.msg("/new", 81)
        self.out()
        sid = self.s.get("cover:101")
        self.assertEqual(cleanup.candidates(self.s, sid, 1, 0), [101])
        self.assertEqual(cleanup.candidates(self.s, sid, 1, 2), [])
        self.a.bind(sid, "real", "model", "workspaceWrite")
        self.assertEqual(cleanup.candidates(self.s, "real", 1, 0), [101])

    def test_hidden_nested_file_no_button(self):
        b = {}
        artifacts.attach(self.a, {}, b, self.a.session("x"), f"[file]({FIXTURE_LINK})")
        self.assertIn("reply_markup", b)
        self.s.put("private:" + path_key(SOURCE_DIR), True)
        b = {}
        artifacts.attach(self.a, {}, b, self.a.session("x"), f"[file]({FIXTURE_LINK})")
        self.assertFalse(b)

    def test_note_voice_opencode(self):
        self.msg("", voice={"file_id": "f", "file_size": 33})
        self.a.action("note_send", "y", 1, 2, "")
        job = self.s.one("select * from jobs where sid='y'")
        with patch("harness_bridge.media.download", return_value=Path("voice.ogg")):
            text, _files = self.a.prepare(job)
        self.assertIn("voice.ogg", text)

    def test_new_template_uses_telegram_time(self):
        touch(self.s, "x", False)
        self.s.sql("update sessions set model='provider/model · low', last=999999 where sid='z'")
        self.msg("/new")
        self.assertNotIn("low", self.out()["text"])
        self.t += 10
        self.msg("more", 83)
        self.msg("/new")
        self.assertIn("low", self.out(102)["text"])

    def test_stop_clear_only_after_confirmation(self):
        self.msg("/new", 81)
        self.out()
        self.a.bind(self.s.get("cover:101"), "actual", "model", "workspaceWrite")
        self.s.sql(
            """insert into jobs values('j',10,81,'actual','codex','running',
               '{"text":"work","files":[]}','turn',1,null)"""
        )
        self.a.live["j"] = Turn(self.a.session("actual"), queue.Queue())
        self.a.action("ui_end", "actual", "clear")
        self.tap(self.out(102), "Остановить и очистить", 102)
        self.assertFalse(self.s.get("ended:actual"))
        self.assertFalse(
            self.s.one(
                "select 1 from outbox where method='deleteMessage' and json_extract(body,'$.message_id')=101"
            )
        )
        self.a.event("j", "end", {"status": "interrupted"})
        self.assertTrue(self.s.get("ended:actual"))
        self.assertTrue(
            self.s.one(
                "select 1 from outbox where method='deleteMessage' and json_extract(body,'$.message_id')=101"
            )
        )

    def test_background_finish_needs_confirmed_stop(self):
        from harness_bridge.session_feed import process

        state = channels.set_channel(self.s, "y", True, anchor="a", owner=1)
        self.s.put("bg_close:y", state["version"])
        process(
            self.a,
            self.a.session("y"),
            state,
            [{"type": "idle", "id": "i", "outcome": "succeeded"}],
        )
        self.assertIsNone(self.s.get("bg_close:y"))
        self.assertTrue(channels.get(self.s, "y")["on"])
        self.assertFalse(self.s.get("ended:y"))

    def test_background_stop_after_idle(self):
        from harness_bridge.session_feed import process

        state = channels.set_channel(self.s, "y", True, anchor="a", owner=1)
        state["busy"] = True
        self.s.put("channel:y", state)
        with patch(
            "harness_bridge.clients.oc",
            side_effect=[{"data": {"y": {}}}, {"data": [{"type": "assistant", "id": "a"}]}, None],
        ):
            self.a.end_chat("y", "stop_clear", [None, state["version"], "a"])
        self.assertTrue(channels.get(self.s, "y")["on"])
        process(
            self.a,
            self.a.session("y"),
            state,
            [{"type": "idle", "id": "i", "outcome": "interrupted"}],
        )
        self.assertFalse(channels.get(self.s, "y")["on"])
        self.assertTrue(self.s.get("ended:y"))

    def test_access_confirm_revoke_race(self):
        self.msg("/access", 81)
        self.tap(self.out(), "Полный")
        warning = self.out()
        self.a.revoke_sessions("x")
        self.tap(warning, "Да, предоставить")
        self.assertEqual(self.a.session("x")["mode"], "base")
