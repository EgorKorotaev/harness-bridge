import unittest, tempfile, subprocess, sys
from pathlib import Path
from harness_bridge.store import Store, singleton
from urllib.parse import quote

SOURCE_DIR = Path(__file__).resolve().parent
FIXTURE_PATH = SOURCE_DIR.name + "/qa/qa.txt"
FIXTURE_LINK = quote(FIXTURE_PATH)


def message(i, text="a", owner=1, **extra):
    return dict(
        update_id=i,
        message={
            "from": {"id": owner},
            "message_id": i,
            "chat": dict(type="private", id=owner),
            "text": text,
            **extra,
        },
    )


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.t = 2000
        self.s = Store(self.folder, lambda: self.t)
        self.addCleanup(self.s.db.close)


class TestRestart(Case):
    def test_inbox(self):
        s = self.s

        def fail():
            s.accept(1, [message(1)])
            raise RuntimeError

        self.assertRaises(RuntimeError, s.atomic, fail)
        self.assertIsNone(s.get("offset"))
        for _ in range(2):
            s.atomic(s.accept, 1, [message(1), message(2, owner=2)])
        self.assertEqual(s.one("select count(*) from inbox")[0], 1)
        self.assertEqual(s.get("offset"), 3)

    def test_boundary(self):
        s = self.s
        s.sql("insert into jobs(id,sid,state) values(1,'a','running')")
        s.send("sendMessage", dict(sid="a", job=1), text="test")
        self.assertIsNotNone(s.claim())
        db = Store(self.folder)
        db.atomic(db.recover)
        self.assertIsNone(db.claim())
        self.assertEqual(db.one("select state from jobs")[0], "interrupted")
        self.assertEqual(db.one("select state from outbox")[0], "unknown")
        db.db.close()

    def test_lock(self):
        with singleton(self.folder):
            p = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from harness_bridge.store import *; from pathlib import Path; singleton(Path("
                    + repr(str(self.folder))
                    + "))",
                ]
            )
            self.assertEqual(p.returncode, 2)
