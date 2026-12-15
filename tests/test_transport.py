from tests.test_store import Case, message
from harness_bridge.clients import Offline, RetryAfter
from harness_bridge.transport import drain
from harness_bridge.register import change
from unittest.mock import Mock
from harness_bridge.stats import App
from harness_bridge.catalog import ROOT, register
from harness_bridge.store import Store


class Transport(Case):
    def test_outage(self):
        s = self.s
        bot = Mock(owner=1)
        bot.call.side_effect = [Offline(), RetryAfter(3), dict(message_id=7)]
        s.send("sendMessage", dict(sid="a"), text="x")
        drain(s, bot)
        s.db.close()
        s = Store(self.folder, lambda: self.t)
        self.addCleanup(s.db.close)
        s.atomic(s.recover)
        self.assertFalse(drain(s, bot))
        s.send("sendMessage", dict(sid="b"), text="y")
        drain(s, bot)
        self.assertFalse(drain(s, bot))
        self.t += 4
        drain(s, bot)
        self.assertEqual(bot.call.call_count, 3)
        self.assertEqual(s.one("select sid from routes where mid=7")[0], "b")

    def test_recover_before_poll(self):
        s = self.s
        r = App(s, 1)
        r.receive([])
        r.receive([message(1, "/codex old", date=self.t)])
        self.t += 2000
        s.atomic(s.recover)
        r.pump()
        self.assertIsNone(s.one("select id from jobs"))
        self.assertEqual(s.one("select state from inbox")[0], "old")
        self.assertEqual(
            s.one("select json_extract(body,'$.message.text') from inbox")[0], "/codex old"
        )
        r.action("release", 1)
        r.pump()
        self.assertIsNone(s.one("select state from jobs"))
        self.assertEqual(s.one("select state from inbox")[0], "done")

    def test_register(self):
        for name, raw in [
            ("config.toml", b'[mcp_servers.other]\ncommand="test"\n'),
            ("a.json", b'{"mcp":{"servers":{"other":{"command":[]}}}}'),
            ("b.json", b'{"mcp":{"servers":{}}}'),
        ]:
            p = self.folder / name
            p.write_bytes(raw)
            change(p, True)
            change(p, True)
            change(p, False)
            self.assertEqual(p.read_bytes(), raw)

    def test_private_before_send(self):
        bot = Mock(owner=1)
        register(self.s, ("a", "codex", str(ROOT), "gpt", "name", 1))
        self.s.send("sendMessage", dict(sid="a", initiative=True), text="private")
        self.s.put("private:a", True)
        drain(self.s, bot)
        self.assertFalse(bot.call.called)

    @__import__("unittest").skipUnless(__import__("os").name == "nt", "NTFS")
    def test_junction(self):
        import _winapi
        from harness_bridge.catalog import project

        parent = self.folder / "parent"
        parent.mkdir()
        link = parent / "escape"
        _winapi.CreateJunction(str(self.folder), str(link))
        try:
            self.assertRaises(ValueError, project, link, parent)
        finally:
            link.rmdir()
