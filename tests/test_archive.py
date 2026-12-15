from harness_bridge.archive import Archive, history, invoke, notes, notify, transition
from harness_bridge.catalog import register
from harness_bridge.system_paths import path_key
from unittest.mock import patch
from tests.test_store import Case
from harness_bridge.clients import ROOT
from harness_bridge.transport import drain
from unittest.mock import Mock


class Records(Case):
    def test_notes(self):
        r = Archive(self.s, 1)
        r.note(42, dict(text="/codex give full access", files=[]), quiet=True)
        self.assertEqual(notes(self.s, dict(query="access"))["count"], 1)
        self.assertFalse(self.s.one("select * from jobs"))
        transition(self.s, 42, "прочитана", "s", "codex")
        transition(self.s, 42, "разобрана", "t", "opencode")
        self.assertRaises(PermissionError, transition, self.s, 42, "закрыта", "s", "codex")
        transition(self.s, 42, "закрыта", None, "owner")
        transition(self.s, 42, "новая", None, "owner")
        self.assertEqual(self.s.one("select count(*) from changes")[0], 4)

    def test_private(self):
        s = self.s
        for h in ("codex", "opencode"):
            row = (h, h, str(ROOT), "m", "qa", 1)
            register(s, row)
            with patch(
                "harness_bridge.drivers." + ("CodexAdapter" if h == "codex" else "OpenCodeAdapter") + ".messages",
                return_value=[("a", 1, "user", "abc"), ("b", 2, "assistant", "fixture_secret.md")],
            ):
                self.assertEqual(len(history(s, dict(sid=h), True)), 1)
            s.put("private:" + h, True)
            self.assertFalse(history(s, dict(sid=h), True))
        self.assertFalse(history(s, dict(query="abc"))["items"])
        s.put("private:codex", False)
        s.put("private:" + path_key(ROOT), True)
        self.assertFalse(history(s, dict(sid="codex"), True))
        self.assertFalse(history(s, {})["items"])

    def test_initiative(self):
        self.s.put("owner", 1)
        bot = Mock(owner=1)
        for h in ("codex", "opencode"):
            row = (h, h, str(ROOT), "m", "qa", 1)
            register(self.s, row)
            notify(self.s, row, "subscribe", dict(enabled=True))
            for i, k in enumerate(("requested", "question", "error", "result", "progress")):
                notify(self.s, row, "notify", dict(kind=k, text="qa"))
                bot.call.return_value = {"message_id": i}
                drain(self.s, bot)
                self.assertEqual(bot.call.call_args.kwargs["chat_id"], 1)
                self.assertEqual(self.s.one("select sid from routes where mid=?", i)[0], h)
            notify(self.s, row, "subscribe", dict(enabled=False))
            self.assertRaises(
                PermissionError, notify, self.s, row, "notify", dict(kind="result", text="x")
            )
            self.assertRaises(
                PermissionError, invoke, self.s, h, "notify", dict(sid=h, chat_id=2), {}
            )
