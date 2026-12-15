from tests.test_store import Case, message
from harness_bridge.recovery import Recovery


class Restart(Case):
    def test_long(self):
        s = self.s
        r = Recovery(s, 1)
        s.atomic(r.receive, [message(1, "/codex old", date=1), message(2, "note", date=2)])
        r.pump()
        self.assertFalse(s.one("select * from outbox"))
        self.assertTrue(s.one("select * from notes"))
        self.assertFalse(s.one("select * from jobs"))
        self.t += 2000
        s.atomic(r.receive, [message(3, "/opencode x", date=self.t - 100)])
        r.pump()
        self.assertEqual(s.one("select count(*) from inbox where state='old'")[0], 2)
        r.action("discard", 3)
        s.atomic(s.recover)
        r.pump()
        self.assertFalse(s.one("select * from jobs"))
        self.assertTrue(s.one("select * from notes"))

    def test_pause(self):
        r = Recovery(self.s, 1)
        r.receive([])
        r.pause(True)
        r.receive([message(1, "/codex x"), message(2, "note")])
        r.pump()
        r.pause(False)
        self.assertIsNone(self.s.one("select * from jobs"))
        self.assertTrue(self.s.one("select * from notes"))
        self.t += 10
        r.receive([message(3, "note2")])
        r.pump()
        self.assertEqual(self.s.one("select count(*) from notes")[0], 2)
