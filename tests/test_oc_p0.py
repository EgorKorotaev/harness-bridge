import queue
import time
from unittest.mock import Mock, patch

from harness_bridge.adapters import Turn
from harness_bridge.catalog import ROOT, register
from harness_bridge.clients import Offline
from harness_bridge.oc_history import History
from harness_bridge.stats import App
from tests.test_store import Case

USER = dict(type="user", id="msg_original")
IDLE = dict(type="idle", id="idle", outcome="succeeded")
MODEL = "sample/test · high"


def response(i):
    return dict(id=str(i), type="assistant", time={}, content=[dict(type="text", text=str(i))])


class Pages(Case):
    def test_long_turn(self):
        for size in (0, 99, 100, 101, 500):
            rows = [IDLE] + [response(i) for i in reversed(range(size))] + [USER]

            def api(path, limit, **params):
                start = int(params.get("cursor", 0))
                self.assertEqual("order" in params, not start)
                end = start + limit
                return dict(
                    data=rows[start:end], cursor=dict(next=str(end) if end < len(rows) else None)
                )

            h = History(USER["id"])
            t = Mock(metrics={}, started=time.monotonic() - 2400)
            h.poll(api, "", t)
            self.assertEqual(h.outcome, "succeeded")
            self.assertEqual(len(h.messages), size)
            self.assertEqual(h.answer, str(size - 1) if size else "")

    def test_boundary_and_steer(self):
        h = History(USER["id"], ["steer"])
        api = Mock()
        t = Mock(metrics={})
        tool = dict(id="t", type="tool", name="read", state=dict(status="completed"))
        row = response(1)
        row["content"].append(tool)
        api.side_effect = [
            dict(data=[row], cursor=dict(next="p")),
            dict(data=[row, USER]),
            dict(
                data=[
                    response(5),
                    dict(id="other", type="user"),
                    IDLE,
                    response(2),
                    dict(id="steer", type="user"),
                    row,
                ]
            ),
        ]
        h.poll(api, "", t)
        h.poll(api, "", t)
        self.assertEqual(t.emit.call_count, 1)
        self.assertEqual(h.result()["text"], "2")

    def test_missing_or_changed_turn(self):
        for page in [
            dict(data=[], cursor=dict(next="repeat")),
            dict(data=[]),
            dict(data=[dict(id="other", type="user"), USER]),
        ]:
            with self.assertRaises(Offline):
                History(USER["id"]).poll(Mock(return_value=page), "", Mock())


class Bridge(Case):
    def setUp(self):
        super().setUp()
        self.app = App(self.s, 1)
        register(self.s, ("sid", "opencode", str(ROOT), MODEL, "test", self.t))
        self.s.sql(
            """insert into jobs values('j',?,12,'sid','opencode','running',
            '{"text":"demo"}','msg_original',?,null)""",
            self.t,
            self.t,
        )
        self.turn = Turn(self.app.session("sid"), queue.Queue())
        self.app.live["j"] = self.turn
        self.turn.turn = USER["id"]
        self.rows = [IDLE, response(1), USER]
        self.posts = []
        self.requests = []
        self.session = dict(
            id="sid",
            location=dict(directory=str(ROOT)),
            model=dict(providerID="sample", id="test", variant="high"),
            time=dict(updated=100),
        )

    def api(self, path, data=None, **params):
        if data is not None or params.get("method") == "POST":
            self.posts.append((path, data))
            if path.endswith("prompt"):
                self.rows[-1] = dict(USER, id=data["id"])
                return dict(data=dict(id=data["id"]))
            self.requests = []
            self.rows.insert(0, IDLE)
            return {}
        return dict(
            data={
                "session/sid": self.session,
                "session/active": {"sid": {"type": "running"}},
                "session/sid/message": self.rows,
                "session/sid/permission": self.requests,
                "session/sid/form": [],
            }.get(path, {})
        )

    def wait(self):
        for _ in range(150):
            self.app.tick()
            if "j" not in self.app.live:
                return
            time.sleep(0.01)
        self.fail("worker still running")

    def test_restart_explicit_result(self):
        self.s.atomic(self.s.recover)
        self.app.live.clear()
        self.assertEqual(self.app.job("j")["state"], "unknown")
        with patch("harness_bridge.adapters.oc", self.api):
            self.app.command("/status", "", 3)
            self.app.review()
            self.app.more("oc_check", "j")
            self.wait()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.app.job("j")["state"], "done")
        self.assertIs(self.s.get("recovered:j"), True)
        with patch("harness_bridge.adapters.oc", self.api), patch("harness_bridge.clients.oc", self.api):
            self.app.more("oc_result", "j")
        self.assertFalse(self.s.get("recovered:j"))

    def test_disconnect_holds_queue(self):
        for state in ("queued", "replacement"):
            self.s.sql(
                "insert into jobs values(?,1,22,'sid','opencode',?,'{}','j',2,null)", state, state
            )
        self.app.event("j", "error", dict(uncertain=True, reason="offline"))
        for j in ("queued", "replacement"):
            self.assertEqual(self.app.job(j)["state"], "held")
        self.assertIn("связь потеряна", self.app.status())
        self.assertNotIn("j", self.app.live)

    def test_outcomes(self):
        for status, state in [
            ("interrupted", "stopped"),
            ("failed", "failed"),
            ("succeeded", "done"),
        ]:
            self.s.sql("update jobs set state='running' where id='j'")
            self.app.event("j", "end", dict(status=status))
            self.assertEqual(self.app.job("j")["state"], state)

    def test_reserve_before_post(self):
        self.s.sql("update jobs set turn=null,state='ready'")
        self.app.live.clear()

        def api(path, data=None, **kw):
            if path == "session/active":
                return dict(data={})
            return self.api(path, data, **kw)

        with patch("harness_bridge.adapters.oc", api):
            self.wait()
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.app.job("j")["turn"], self.posts[0][1]["id"])
        self.assertEqual(self.app.job("j")["state"], "done")

    def test_stale_and_double(self):
        self.rows = [response(1), USER]
        self.requests = [dict(id="r", action="read", resources=["x"])]
        for _ in range(2):
            self.turn.commands.put(("answer", ["permission", "r", dict(decision="once")]))
        with patch("harness_bridge.adapters.oc", self.api), patch("harness_bridge.adapters.time.sleep"):
            self.assertEqual(self.turn.observe()["status"], "succeeded")
        self.assertEqual(len(self.posts), 1)

    def test_reconnect_never_auto_approves(self):
        self.s.sql("update sessions set mode='full'")
        self.turn.session["reconnect"] = "msg_original"
        for rid in ("r", "s"):
            self.app.ask(
                "j", dict(id=rid, method="permission", params=dict(action="read", resources=["x"]))
            )
        self.assertTrue(self.turn.commands.empty())
        self.app.event("j", "closed", dict(ids=["r"]))
        self.assertEqual(self.s.one("select count(*) from questions where state='waiting'")[0], 1)
        self.assertIn("ждёт разрешения", self.app.status())

    def test_temporary_read_error(self):
        def api(path, **kw):
            if path == "session/sid/message" and not getattr(api, "once", False):
                api.once = True
                raise Offline("read")
            return self.api(path, **kw)

        with patch("harness_bridge.adapters.oc", api), patch("harness_bridge.adapters.time.sleep"):
            self.assertEqual(self.turn.observe()["text"], "1")
        self.assertFalse(self.posts)

    def test_replacement_needs_interruption(self):
        self.s.sql(
            "insert into jobs values('next',1,22,'sid','opencode','replacement','{}','j',2,null)"
        )
        for status, expected in [("failed", "held"), ("interrupted", "ready")]:
            self.s.sql("update jobs set state='stopping' where id='j'")
            self.s.sql("update jobs set state='replacement' where id='next'")
            self.app.event("j", "end", dict(status=status))
            self.assertEqual(self.app.job("next")["state"], expected)

    def test_foreign_question(self):
        self.rows = [response(1), USER]
        self.requests = [dict(id="r", source=dict(messageID="other"))]
        self.turn.commands.put(("answer", ["permission", "r", dict(decision="once")]))

        def finish(_):
            self.rows.insert(0, IDLE)

        with patch("harness_bridge.adapters.oc", self.api), patch("harness_bridge.adapters.time.sleep", finish):
            self.turn.observe()
        self.assertFalse(self.posts)

    def test_no_retry_after_lost_receipt(self):
        self.s.sql("update jobs set turn=null,state='ready'")
        self.app.live.clear()

        def api(path, data=None, **kw):
            if path == "session/active":
                return dict(data={})
            result = self.api(path, data, **kw)
            if path.endswith("prompt"):
                raise Offline("timeout")
            return result

        with patch("harness_bridge.adapters.oc", api):
            self.wait()
            self.assertEqual(self.app.job("j")["state"], "unknown")
            self.app.more("oc_check", "j")
            self.wait()
        self.assertEqual(self.app.job("j")["state"], "done")
        self.assertEqual(len(self.posts), 1)

    def test_cancel_before_request(self):
        self.turn.commands.put(("stop", None))
        with patch("harness_bridge.adapters.oc", self.api):
            self.turn.run("demo")
        self.assertFalse(self.posts)

    def test_tool_error_once(self):
        h = History(USER["id"])
        part = dict(id="id", type="tool", name="read", state=dict(status="running"))
        row = response(1)
        row["content"].append(part)
        self.rows = [row, USER]
        h.poll(self.api, "session/sid/", self.turn)
        self.assertTrue(self.turn.events.empty())
        part["state"]["status"] = "error"
        h.poll(self.api, "session/sid/", self.turn)
        _, kind, data = self.turn.events.get_nowait()
        for _ in range(2):
            self.app.event("j", kind, data)
        self.assertEqual(self.s.one("select count(*) from events where kind='tool'")[0], 1)
        self.assertTrue(data["failed"])

    def test_legacy_interrupted(self):
        self.s.sql("update jobs set state='done'")
        self.s.event("end", "sid", job="j", status="interrupted")
        self.s.atomic(self.s.recover)
        self.assertEqual(self.app.job("j")["state"], "stopped")

    def test_lost_session_must_match_project(self):
        self.session["id"] = "elsewhere"
        self.turn.session["reconnect"] = "msg_original"
        with patch("harness_bridge.adapters.oc", self.api):
            self.turn.run("")
        _, kind, data = self.turn.events.get_nowait()
        self.assertEqual(kind, "error")
        self.assertTrue(data["uncertain"])
        self.assertFalse(self.posts)

    def test_completed_while_reconnected(self):
        self.turn.session["reconnect"] = "msg_original"
        self.rows = [response(1), USER]

        def complete(_):
            self.rows.insert(0, IDLE)

        with patch("harness_bridge.adapters.oc", self.api), patch("harness_bridge.adapters.time.sleep", complete):
            self.turn.run("")
        self.assertFalse(self.turn.found_finished)
        self.assertFalse(self.posts)
