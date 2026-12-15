from tests.test_store import Case, message, FIXTURE_PATH
from harness_bridge.clients import ROOT
from harness_bridge.media import *
from unittest.mock import patch, Mock
from io import BytesIO


class Files(Case):
    def test_names(self):
        item = dict(kind="document", name="../CON:bad.exe", file="1")
        bot = Mock(key="dummy")
        bot.call.return_value = {"file_path": "qa"}
        with patch("harness_bridge.media.urlopen", side_effect=lambda *a, **kw: BytesIO(b"qa")):
            paths = [download(bot, self.folder, sid, item) for sid in ("a", "a", "b")]
        self.assertEqual(len(set(paths)), 3)
        self.assertNotEqual(paths[0].parent, paths[2].parent)
        self.assertTrue(all(p.is_relative_to(self.folder) for p in paths))
        self.assertRaises(Offline, download, bot, self.folder, "a", dict(item, size=21_000_000))
        self.assertRaises(Offline, download, bot, self.folder, "a", dict(item, kind="sticker"))
        bot.call.side_effect = ValueError
        self.assertRaises(Offline, download, bot, self.folder, "a", item)

    def test_album(self):
        r = Media(self.s, 1)
        r.receive([])
        r.receive([message(i, media_group_id="a", photo=[dict(file_id=str(i))]) for i in (1, 2)])
        r.pump()
        self.t += 3
        r.pump()
        rows = list(self.s.sql("select body from notes"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(json.loads(rows[0][0])["files"]), 2)

    def test_return_and_note(self):
        from harness_bridge.catalog import register
        from harness_bridge.transport import drain

        bot = Mock(key="dummy", owner=1)
        bot.call.return_value = {"file_path": "fixture"}
        s = self.s
        r = Media(s, 1)
        r.bot = bot
        r.receive([])
        r.receive([message(1, document=dict(file_id="d", file_name="test.txt"))])
        r.pump()
        self.assertFalse(bot.call.called)
        with patch("harness_bridge.media.urlopen", return_value=BytesIO(b"qa")):
            r.command("/save", "1", 2)
        self.assertEqual(next((s.folder / "files/notes").glob("*.txt")).read_bytes(), b"qa")
        register(s, ("a", "codex", str(ROOT), "gpt", "title", 1))
        s.put("selected:codex", "a")
        r.command("/file", "codex " + FIXTURE_PATH, 4)
        with patch("harness_bridge.transport.upload", return_value={"message_id": 89}):
            while drain(s, bot):
                pass
        self.assertEqual(s.one("select sid from routes where mid=89")[0], "a")

    def test_addressed_album(self):
        from harness_bridge.catalog import register
        from harness_bridge.adapters import Turn

        r = Media(self.s, 1)
        r.receive([])
        register(self.s, ("a", "codex", str(ROOT), "m", "qa", self.t))
        self.s.put("selected:codex", "a")
        r.receive(
            [
                message(1, "/codex inspect", media_group_id="a", photo=[dict(file_id="1")]),
                message(2, media_group_id="a", document=dict(file_id="2", file_name="test.txt")),
            ]
        )
        self.t += 3
        r.process(self.s.one("select * from inbox where id=1"))
        job = self.s.one("select * from jobs")
        r.bot = Mock(key="dummy")
        r.bot.call.return_value = {"file_path": "fixture"}
        with patch("harness_bridge.media.urlopen", side_effect=lambda *a, **kw: BytesIO(b"qa")):
            text, files = r.prepare(job)
        self.assertEqual(len(files), 2)
        self.assertIn("test.txt", text)
        self.assertEqual(Turn(r.session("a"), None).inputs(text, files)[1]["type"], "localImage")
