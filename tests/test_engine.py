from tests.test_store import Case
from harness_bridge.engine import Engine
from harness_bridge.catalog import register, ROOT
from harness_bridge.output import render, header
from harness_bridge.adapters import Turn
import json


class Events(Case):
    def setUp(self):
        super().setUp()
        self.r = Engine(self.s, 1)
        for sid in ("a", "b"):
            register(self.s, (sid, "codex", str(ROOT), "model", sid, self.t))
            self.s.sql(
                "insert into jobs values(?,?,?,?,?,'running',?,null,?,null)",
                sid,
                self.t,
                ord(sid),
                sid,
                "codex",
                '{"text":"x"}',
                self.t,
            )
            self.r.live[sid] = Turn(self.r.session(sid), self.r.events)

    def test_mix(self):
        for sid in ("a", "b"):
            self.r.event(sid, "started", dict(turn=sid + "turn"))
        for sid in ("b", "a"):
            self.r.event(sid, "end", dict(status="completed", text=sid + "😀" * 5000))
        count = 0
        while row := self.s.claim():
            if row["method"] == "sendMessage":
                body = json.loads(row["body"])
                sid = json.loads(row["route"])["sid"]
                self.assertEqual(body["reply_parameters"]["message_id"], ord(sid))
                self.assertIn(f"Codex · {ROOT.name}", body["text"].splitlines()[0])
                self.assertEqual(body["text"].splitlines()[1], "<code>model</code>")
                count += 1
        self.assertGreaterEqual(count, 6)

    def test_clock(self):
        r = self.r
        r.ask("a", dict(id="q", method="form", params=dict(fields=[dict(key="t", type="string")])))
        for _ in range(20):
            self.t += 60
            r.event("b", "activity", dict(stage="commandExecution"))
            self.assertNotIn("тишина", r.status(True))
        self.t += 121
        for _ in range(2):
            self.assertIn("тишина", r.status(True))
        self.assertIsNone(self.s.get("warn:a"))
        r.event("b", "activity", dict(stage="ответ"))
        self.assertNotIn("тишина", r.status())
        self.assertEqual(self.s.one("select count(*) from outbox where method='sendMessage'")[0], 2)

    def test_html(self):
        m = dict(
            window=dict(measured=250, limit=1000),
            limits=dict(primary=dict(usedPercent=17, windowDurationMins=300, resetsAt=100)),
        )
        head = header(self.r.session("a"), m)
        self.assertIn(f"Codex · {ROOT.name}", head)
        self.assertIn("<blockquote expandable>", head)
        self.assertIn("🟢 250 · 25%", head)
        self.assertIn("Свободно · 750", head)
        self.assertIn("A&amp;B", header(dict(h="opencode", title="B", model="A&B"), m))
        self.assertIn("83%", head)
        self.assertIn("5 ч", head)
        self.assertNotIn("сброс", head)
        self.assertNotIn("МСК", head)
        parts = list(render("> ёж\n\n[тест](https://a)\n\n```\n" + ("<😀&" * 2000) + "\n```", head))
        self.assertIn("href=", parts[0])
        self.assertEqual(
            "".join(parts).count("&lt;😀&amp;")
            + "".join(parts).count("&lt;😀</pre>")
            + "".join(parts).count("&lt;</pre>"),
            2000,
        )
        for p in parts:
            self.assertEqual(p.count("<pre>"), p.count("</pre>"))
            self.assertLess(len(p.encode("utf-16-le")), 8192)

    def test_remote_busy(self):
        from unittest.mock import patch

        self.r.event("a", "remote_busy", dict(marker="original"))
        self.r.action("remote", "a", "queue", "original")
        with patch("harness_bridge.clients.oc", return_value={"data": {"a": {"type": "running"}}}):
            self.r.tick()
            self.assertEqual(self.r.job("a")["state"], "queued")
        self.t += 6
        with (
            patch("harness_bridge.clients.oc", return_value={"data": {}}),
            patch.object(self.r, "launch") as launch,
        ):
            self.r.tick()
            self.assertEqual(self.r.job("a")["state"], "ready")
            launch.assert_called_once()
