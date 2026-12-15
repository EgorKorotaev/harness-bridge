import json
import os
from pathlib import Path
import tempfile
import time
import subprocess
import sys
import unittest
from unittest.mock import patch, Mock

if __name__ == "__main__":
    # The detached loopback receiver starts with the script's directory on sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_bridge.background import alive, identity, spawn, wait_for
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline
from harness_bridge.handoff import freeze, submit
from harness_bridge.stats import App
from harness_bridge.store import Store, singleton
from tests.test_pairing import FixtureBot
from tests.test_store import Case
from harness_bridge import worker


class Loopback(FixtureBot):
    def call(self, op, **kw):
        if op == "getUpdates":
            time.sleep(0.04)
            return []
        if op in ("editMessageText", "sendChatAction", "setMessageReaction"):
            return True
        return super().call(op, **kw)


def serve_fixture():
    from harness_bridge.receiver import serve

    with singleton():
        s = Store()
        try:
            s.put("owner", 77)
            s.put("initialized", True)
            s.put("bot_id", 555)
            serve(s, Loopback(), monitor=False)
        finally:
            s.db.close()


class Commands(unittest.TestCase):
    def test_detach_conflict_status_stop(self):
        with tempfile.TemporaryDirectory(prefix="Иван Петров ") as tmp:
            home = Path(tmp) / "Приёмник"
            env = dict(os.environ, HARNESS_BRIDGE_HOME=str(home))

            def cli(cmd):
                return subprocess.run(
                    [sys.executable, "-X", "utf8", "-m", "harness_bridge", cmd],
                    capture_output=True,
                    encoding="utf-8",
                    env=env,
                    timeout=12,
                )

            self.assertEqual(cli("status").returncode, 0)
            s = Store(home)
            initial = spawn(str(Path(__file__).resolve()), folder=home)
            try:
                self.assertTrue(wait_for(lambda: alive(s.get("runtime")), 8))
                self.assertEqual(cli("start").returncode, 0)
                self.assertIn(str(s.get("runtime")["pid"]), cli("status").stdout)
                duplicate = spawn(str(Path(__file__).resolve()), folder=home)
                self.assertEqual(duplicate.wait(timeout=8), 2)
                self.assertTrue(wait_for(lambda: s.get("menu") == "ok", 4))
                self.assertEqual(cli("stop").returncode, 0)
                self.assertEqual(initial.wait(timeout=3), 0)
                self.assertFalse(s.get("runtime"))
                self.assertEqual(cli("stop").returncode, 0)
            finally:
                if initial.poll() is None:
                    s.put("control", "exit")
                    initial.wait(timeout=3)
                s.db.close()


class Transfer(Case):
    def setUp(self):
        super().setUp()
        s = self.s
        s.put("owner", 77)
        s.put("runtime", identity())
        self.app = App(s, 77)
        register(s, ("abc", "codex", str(ROOT), "model", "Fixture", s.now()))
        for i in range(6):
            s.sql(
                "insert into jobs values(?,?,?,?,?,?,?,null,?,null)",
                str(i),
                s.now(),
                23 + i,
                "abc",
                "codex",
                "queued" if i else "running",
                json.dumps(dict(text="test", files=[])),
                s.now(),
            )
        self.turn = worker.attach(self.app, "0", self.app.job("0"), dict(self.app.session("abc")))
        self.turn.turn = "turn"
        s.sql("update jobs set turn='turn' where id='0'")
        s.sql(
            "insert into workers values(?,?,?,null)",
            "0",
            json.dumps(identity()),
            json.dumps(self.turn.session),
        )

    def test_paused(self):
        self.s.put("paused_queue:abc", True)
        freeze(self.app)
        self.assertEqual(self.s.one("select count(*) from jobs where state='queued'")[0], 5)
        self.assertIsNone(self.s.one("select 1 from transfers"))

    def test_third_receipt_unknown(self):
        from harness_bridge.handoff import reserve, prepare_batch, seal

        batch = prepare_batch(self.app, self.turn)
        batch[0][2] = [str(ROOT / "file.png")]
        reserve(self.s, self.turn, batch)
        self.turn.client = Mock()
        self.turn.client.call.side_effect = [
            {"queuedSubmission": {"id": "a"}},
            {"queuedSubmission": {"id": "b"}},
            Offline(),
        ]
        submit(self.s, self.turn, batch)
        seal(self.s)
        self.assertEqual(self.turn.client.call.call_count, 3)
        self.assertEqual(
            self.turn.client.call.call_args_list[0].kwargs["input"][1]["type"], "localImage"
        )
        self.assertEqual(
            [self.app.job(str(i))["state"] for i in range(1, 6)],
            ["accepted", "accepted", "unknown", "held", "held"],
        )
        submit(self.s, self.turn, batch)
        self.assertEqual(self.turn.client.call.call_count, 3)

    def test_offline_outcome_and_duplicate(self):
        from harness_bridge.channels import publish, accepted

        s = self.s
        accepted(s, self.app.job("0"), "turn", 77)
        for i in range(10):
            worker.enqueue(s, "0", "event", ["0", "session_reply", {"mid": str(i), "text": "old"}])
        worker.enqueue(s, "0", "event", ["0", "end", {"status": "completed", "text": "old"}])
        self.t = 2001
        app = App(s, 77)
        s.atomic(worker.resume, app)
        worker.drain(app)
        self.assertEqual(app.job("0")["state"], "done")
        self.assertFalse(app.live)
        for i in range(10):
            publish(app, "abc", str(i), "old")
        self.assertIsNone(s.one("select 1 from outbox"))
        self.assertFalse(s.one("select 1 from mailbox"))

    def test_resume_before_end(self):
        s = self.s
        s.put("voice", "text")
        s.sql("delete from jobs where state='queued'")
        app = App(s, 77)
        s.atomic(worker.resume, app)
        self.assertIn("0", app.live)
        self.assertEqual(app.job("0")["state"], "running")
        worker.enqueue(s, "0", "event", ["0", "started", {"turn": "turn"}])
        worker.enqueue(s, "0", "event", ["0", "session_reply", {"mid": "t1", "text": "fresh"}])
        worker.enqueue(s, "0", "event", ["0", "end", {"status": "completed", "text": "fresh"}])
        worker.drain(app)
        worker.drain(app)
        self.assertEqual(s.one("select count(*) from outbox where body like '%fresh%'")[0], 1)
        self.assertFalse(app.live)

    def test_queued_input_is_not_proof_of_completion(self):
        from harness_bridge import reconcile

        with patch(
            "harness_bridge.reconcile.oc",
            return_value=dict(data=[dict(type="user", id="second"), dict(type="user", id="first")]),
        ):
            self.assertEqual(reconcile.oc_receipt("session", "first"), ("first", "accepted"))
        with patch("harness_bridge.reconcile.Codex") as client:
            from harness_bridge.clients import Offline

            client.return_value.call.return_value = {
                "thread": dict(id="abc", cwd=str(ROOT), archived=True)
            }
            with self.assertRaises(Offline):
                reconcile.check(self.s, self.app.job("0"))
            self.assertEqual(client.return_value.call.call_count, 1)

    def test_codex_recovers_lost_native_receipt_by_client_id(self):
        from harness_bridge import reconcile

        s = self.s
        s.sql("update jobs set state='unknown',turn='uncertain' where id='3'")
        s.put("submission:3", "local-key")

        def fake(op, **params):
            if op == "thread/read":
                return {"thread": {"id": "abc", "cwd": str(ROOT)}}
            if op == "thread/queue/list":
                return {"data": []}
            if op == "thread/turns/list":
                item = {"type": "userMessage", "clientId": "local-key"}
                return {"data": [{"id": "remote-turn", "status": "completed", "items": [item]}]}
            self.fail(op)

        with patch("harness_bridge.reconcile.Codex") as client:
            client.return_value.call.side_effect = fake
            self.assertEqual(reconcile.check(s, self.app.job("3")), "completed")
        self.assertEqual(self.app.job("3")["state"], "done")
        self.assertEqual(self.app.job("3")["turn"], "remote-turn")
        self.assertFalse(s.one("select 1 from outbox"))

    def test_completion_at_exit_with_ready_tail(self):
        s = self.s
        s.sql("delete from jobs where id not in ('0','1')")
        worker.enqueue(s, "0", "event", ["0", "session_reply", {"mid": "prior", "text": "late"}])
        worker.enqueue(s, "0", "event", ["0", "end", {"status": "completed", "text": "late"}])
        worker.enqueue(s, "0", "event", ["0", "finished", {}])

        def accepted(row):
            s.sql("update jobs set state='running' where id=?", row["id"])

        with patch.object(self.app, "launch", side_effect=accepted) as launch:
            freeze(self.app)
        launch.assert_called_once()
        self.assertEqual(self.app.job("1")["state"], "running")
        self.assertFalse(s.one("select 1 from outbox"))

    def test_question_kept_for_explicit_request(self):
        s = self.s
        req = dict(
            method="item/commandExecution/requestApproval",
            id="ask-1",
            params=dict(command="test", availableDecisions=["accept", "decline"]),
        )
        worker.enqueue(s, "0", "event", ["0", "ask", {"request": req}])
        self.t += 1
        app = App(s, 77)
        s.atomic(worker.resume, app)
        worker.drain(app)
        self.assertFalse(s.one("select 1 from outbox"))
        row = s.one("select * from questions where state='parked'")
        self.assertIsNotNone(row)
        app.action("parked", row["id"])
        self.assertTrue(s.one("select 1 from questions where state='waiting'"))
        self.assertFalse(s.one("select 1 from mailbox where kind='command'"))


if __name__ == "__main__":
    serve_fixture()
