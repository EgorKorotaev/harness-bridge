import json
from unittest.mock import Mock, patch

from harness_bridge import retry_jobs
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline
from harness_bridge.stats import App
from tests.test_store import Case


class RetryJobs(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.s.put("voice", "text")
        self.a = App(self.s, 1)
        self.a.receive([])
        register(self.s, ("sid", "codex", str(ROOT), "model", "Demo", self.t))
        self.body = dict(text="", files=[dict(kind="voice", file="voice-ref", size=34)])
        self.s.sql(
            "insert into jobs values('j',?,912,'sid','codex','running',?,null,?,?)",
            self.t, json.dumps(self.body), self.t, "подключение",
        )

    def fail_job(self, reason="Offline", **kw):
        self.s.atomic(self.a.event, "j", "error", dict(reason=reason, **kw))

    def test_attachment_preparation_failure(self):
        self.s.sql("update jobs set state='ready'")
        with patch("harness_bridge.media.download", side_effect=Offline("unavailable")):
            self.a.launch(self.a.job("j"))
            self.s.atomic(self.a.event, *self.a.events.get(timeout=3))
        self.assertIn("Отправить заново", str(self.next_message()))
        self.assertIsNone(self.s.get("attempt:j"))

    def next_message(self, mid=913):
        while row := self.s.claim():
            msg = row["method"] in ("sendMessage", "editMessageText")
            self.s.atomic(self.s.receipt, row, dict(message_id=mid) if msg else True)
            if msg:
                return json.loads(row["body"])
        self.fail("no message")

    def tap(self, body, label, mid=913):
        rows = body["reply_markup"]["inline_keyboard"]
        b = next(b for row in rows for b in row if label in b["text"])
        self.s.atomic(self.a.callback, dict(id="click", data=b["callback_data"],
                                           message=dict(message_id=mid)))

    def test_voice_input_and_double_tap(self):
        self.fail_job()
        warning = self.next_message()
        self.assertIn("не отправлен", warning["text"])
        self.assertEqual(warning["reply_parameters"]["message_id"], 912)
        self.assertIsNone(self.s.get("result:j"))
        self.assertNotIn("Получить ответ", str(warning))
        self.tap(warning, "Отправить заново")
        self.tap(warning, "Отправить заново")
        job = self.a.job("j")
        self.assertEqual(job["state"], "ready")
        self.assertEqual(json.loads(job["body"]), self.body)
        self.assertEqual(self.s.one("select count(*) from jobs")[0], 1)
        with patch("harness_bridge.media.download", return_value=ROOT / "voice.ogg") as download:
            self.assertEqual(self.a.prepare(job)[1], [ROOT / "voice.ogg"])
            self.assertEqual(download.call_count, 1)

    def test_opencode_before_post(self):
        self.s.sql("update jobs set h='opencode',body=?", json.dumps(dict(text="try", files=[])))
        self.s.sql("update sessions set h='opencode'")
        self.fail_job("OpenCode session")
        self.s.atomic(self.s.recover, 1)
        job = self.a.job("j")
        self.assertEqual(retry_jobs.option(self.s, job)[1], "retry_input")
        self.assertEqual(json.loads(job["body"])["text"], "try")

    def test_no_resend_on_uncertain_start(self):
        self.s.put("attempt:j", dict(at=self.t))
        self.fail_job()
        msg = self.next_message()
        self.assertIn("История", str(msg))
        self.assertNotIn("Отправить заново", str(msg))
        self.a.action("retry_input", "j", self.s.get("retry_id:j"))
        self.assertEqual(self.a.job("j")["state"], "interrupted")

    def test_lost_receipt_then_restart(self):
        self.s.put("attempt:j", dict(at=self.t))
        self.s.put("submission:j", "client-id")
        self.fail_job()
        self.s.atomic(self.s.recover, 1)
        self.assertEqual(retry_jobs.option(self.s, self.a.job("j"))[1], "fetch_output")

    def test_status_and_dismiss(self):
        self.fail_job()
        self.next_message()
        self.a.review()
        prompt = self.next_message(916)
        self.assertIn("№912", prompt["text"])
        self.assertIn("Отправить заново", str(prompt))
        self.tap(prompt, "Снять", 916)
        self.assertEqual(self.a.job("j")["state"], "cancelled")
        self.assertFalse(self.s.get("retry_id:j"))

    def test_stale_private_or_paused(self):
        self.fail_job()
        action = retry_jobs.option(self.s, self.a.job("j"))[1:]
        for key in ("private:sid", "paused_queue:sid", "ended:sid", "pause"):
            self.s.put(key, True)
            self.a.action(*action)
            self.assertEqual(self.a.job("j")["state"], "interrupted")
            self.s.put(key, False)
        self.s.put("attempt:j", dict(at=self.t))
        self.a.action(*action)
        self.assertEqual(self.a.job("j")["state"], "interrupted")

    def test_fetch_only_matching_turn_no_resubmit(self):
        self.fail_job(codex_turn="turn-original")
        msg = self.next_message()
        self.assertNotIn("Отправить заново", str(msg))
        client = Mock()
        client.call.side_effect = [
            {"thread": {"id": "sid", "cwd": str(ROOT)}},
            {"data": [dict(id="new", status="completed", items=[
                dict(type="agentMessage", id="x", text="other reply")])], "nextCursor":"p"},
            {"data": [dict(id="turn-original", status="completed", items=[
                dict(type="agentMessage", id="a", phase="commentary", text="progress"),
                dict(type="agentMessage", id="b", text="expected reply")])]},
        ]
        with patch.object(retry_jobs, "Codex", return_value=client):
            self.tap(msg, "Получить ответ")
            self.s.atomic(self.a.event, *self.a.events.get(timeout=3))
        self.assertEqual([x.args[0] for x in client.call.call_args_list],
                         ["thread/read", "thread/turns/list", "thread/turns/list"])
        reply = self.next_message(914)
        self.assertIn("expected reply", reply["text"])
        self.assertNotIn("progress", reply["text"])
        self.assertNotIn("other reply", reply["text"])
        self.assertEqual(self.a.job("j")["state"], "done")

    def test_failed_fetch_keeps_button(self):
        self.fail_job(codex_turn="turn-original")
        with patch.object(retry_jobs, "Codex", side_effect=Offline("no connection")):
            self.tap(self.next_message(), "Получить ответ")
            self.s.atomic(self.a.event, *self.a.events.get(timeout=3))
        self.assertIn("Получить ответ", str(self.next_message(915)))
        self.assertEqual(self.a.job("j")["state"], "interrupted")

    def test_wrong_project_does_not_read_turns(self):
        self.fail_job(codex_turn="turn-original")
        client = Mock()
        client.call.return_value = {"thread": {"id": "sid", "cwd": str(self.folder)}}
        with patch.object(retry_jobs, "Codex", return_value=client):
            self.tap(self.next_message(), "Получить ответ")
            self.s.atomic(self.a.event, *self.a.events.get(timeout=3))
        self.assertEqual(client.call.call_count, 1)
        self.assertIn("Получить ответ", str(self.next_message(915)))
