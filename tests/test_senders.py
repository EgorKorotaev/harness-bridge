import json
import sqlite3
import threading
import time
from unittest.mock import Mock, patch

from harness_bridge import transport
from harness_bridge.clients import Offline
from harness_bridge.senders import Sender, degraded, warnings
from harness_bridge.store import Store
from tests.test_store import Case


class Senders(Case):
    def setUp(self):
        super().setUp()
        self.bot = Mock(owner=1)
        self.bot.call.return_value = {"message_id": 55}
        self.net = transport.Transport(Mock(s=self.s), self.bot)
        self.net.poll = self.net.stop.wait
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.net.stop.set()
        for thread in self.net.threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())

    def wait(self, test):
        end = time.monotonic() + 6
        while not test():
            if time.monotonic() >= end:
                self.fail("thread did not recover")
            time.sleep(0.02)

    def run_locked(self, after_send):
        # Use actual SQLite writer contention. Signal precisely where to take the lock.
        connected = threading.Barrier(3)
        sent = threading.Event()
        resume = threading.Event()
        now = self.t
        def factory(folder):
            s = Store(folder, lambda: now)
            s.sql("pragma busy_timeout=100")
            if not self.net.connected:
                connected.wait(5)
            return s

        def api(method, **params):
            if after_send and method == "sendMessage":
                sent.set()
                resume.wait(5)
            return {"message_id": 55} if method == "sendMessage" else True

        self.bot.call.side_effect = api
        self.s.send("sendMessage", dict(sid="demo"), text="private input")
        if not after_send:
            self.s.send("answerCallbackQuery", callback_query_id="private callback")
        with patch.object(transport, "Store", factory):
            self.net.start()
            connected.wait(5)
            if after_send:
                self.net.connected = True
                self.assertTrue(sent.wait(4))
            self.s.sql("begin immediate")
            try:
                self.net.connected = True
                resume.set()
                affected = self.net.senders[:1] if after_send else self.net.senders
                self.wait(lambda: all(lane.error for lane in affected))
                if after_send:
                    self.assertIsNone(self.net.senders[1].error)
                self.assertTrue(degraded(self.net.health(self.s)))
                self.assertTrue(all(t.is_alive() for t in self.net.threads))
                self.assertEqual(self.bot.call.call_count, int(after_send))
            finally:
                self.s.sql("rollback")
                resume.set()
            self.wait(lambda: not self.s.one("select 1 from outbox where state!='sent'"))
            self.wait(lambda: not degraded(self.net.health(self.s)))
        self.assertEqual(self.s.one("select sid from routes where mid=55")[0], "demo")
        self.assertEqual(self.bot.call.call_count, 1 if after_send else 2)
        events = [json.loads(r[0]) for r in self.s.sql(
            "select metrics from events where kind='sender_recovered'")]
        expected = {"messages"} if after_send else {"buttons", "messages"}
        self.assertEqual({e["lane"] for e in events}, expected)
        self.assertNotIn("private", str(events))

    def test_locked_before_claim_recovers_both(self):
        self.run_locked(False)

    def test_locked_after_response_persists_receipt_once(self):
        self.run_locked(True)

    def test_missing_receipt_never_resends(self):
        lane = Sender(False)
        s = self.s
        s.send("sendMessage", dict(sid="x", series="a"), text="one")
        s.send("sendMessage", dict(sid="x", series="a"), text="two")
        self.bot.call.side_effect = Offline("secret text")
        with patch.object(s, "atomic", side_effect=sqlite3.OperationalError("locked")):
            with self.assertRaises(sqlite3.OperationalError):
                transport.drain(s, self.bot, False, lane)
        transport.drain(s, self.bot, False, lane)
        self.assertFalse(transport.drain(s, self.bot, False, lane))
        self.assertEqual(self.bot.call.call_count, 1)
        self.assertEqual([x[0] for x in s.sql("select state from outbox order by id")], ["unknown","held"])
        self.assertNotIn("secret", str(self.s.one("select metrics from events")[0]))

    def test_dead_thread_replaced_but_slow_thread_not_duplicated(self):
        real = self.net.send_loop
        def exit_once(callbacks):
            if callbacks:
                real(callbacks)
        with patch.object(self.net, "send_loop", side_effect=exit_once):
            self.net.start()
            self.net.threads[1].join(3)
            self.assertFalse(self.net.threads[1].is_alive())
        self.s.send("sendMessage", text="waiting")
        self.t += 60
        status = self.net.health(self.s)
        self.assertTrue(degraded(status))
        self.assertEqual(status["messages"]["age"], 60)
        self.assertIn("60", str(list(warnings(status))))
        self.assertTrue(self.net.threads[1].is_alive())
        replacement = self.net.threads[1]
        self.net.senders[0].progress -= 50
        self.net.health(self.s)
        self.assertIs(self.net.threads[1], replacement)
        self.net.connected = True
        self.wait(lambda: self.s.one("select 1 from outbox where state='sent'"))
        self.assertEqual(self.bot.call.call_count, 1)

    def test_bad_receipt_only_blocks_its_own_series(self):
        s = self.s
        for series in ("one", "one", "two"):
            s.send("sendMessage", dict(series=series, sid="x"), text="fixture")
        self.bot.call.side_effect = [True, {"message_id": 41}]
        self.assertTrue(transport.drain(s, self.bot))
        self.assertTrue(transport.drain(s, self.bot))
        self.assertFalse(transport.drain(s, self.bot))
        states = [r[0] for r in s.sql("select state from outbox order by id")]
        self.assertEqual(states, ["unknown", "held", "sent"])
        self.assertEqual(self.bot.call.call_count, 2)

    def test_loop_survives_unavailable_log(self):
        with patch.object(self.s, "event", side_effect=sqlite3.OperationalError("locked")):
            self.s.loop_error(RuntimeError())

    def test_idle_queues_do_not_need_write_lock(self):
        other = Store(self.folder)
        self.addCleanup(other.db.close)
        self.s.sql("pragma busy_timeout=30")
        other.sql("begin immediate")
        try:
            self.assertIsNone(self.s.claim(True))
            self.assertIsNone(self.s.claim(False))
        finally:
            other.sql("rollback")
