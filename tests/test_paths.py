import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from harness_bridge import catalog
from harness_bridge import properties
from harness_bridge import system_paths
from harness_bridge.dialog_state import touch
from harness_bridge.media import outgoing
from harness_bridge.stats import App
from tests.test_store import Case


class ProjectPaths(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.app = App(self.s, 1)
        # A synthetic second project outside the release folder.
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd().parent, prefix="Проект qa ")
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def test_select_unregistered_and_confirm_subdirectory(self):
        with patch("harness_bridge.properties.documents", return_value=self.project):
            d = properties.config(self.app, "codex")
        self.assertEqual(d["path"], str(self.project / "HarnessBridge"))
        self.assertFalse(Path(d["path"]).exists())
        properties.enter_path(self.app, "codex", d["rev"], None, str(self.project))
        self.assertFalse(Path(d["path"]).exists())
        folder = self.project / "Данные и графики"
        properties.enter_path(self.app, "codex", d["rev"], str(self.project), folder.name)
        self.assertFalse(folder.exists())
        properties.change(self.app, "codex", d["rev"], "mkdir", str(folder))
        self.assertTrue(folder.is_dir())
        self.assertEqual(properties.config(self.app, "codex")["path"], str(folder))
        properties.change(self.app, "codex", d["rev"], "mkdir", str(folder / "stale"))
        self.assertFalse((folder / "stale").exists())

    def test_documents_created_only_on_create(self):
        with patch("harness_bridge.properties.documents", return_value=self.project):
            d = properties.config(self.app, "codex")
        d["model"] = "mock"
        with patch("harness_bridge.properties.options", return_value={"mock": []}):
            properties.create(self.app, d, "codex")
        self.assertTrue(Path(d["path"]).is_dir())
        self.assertEqual(self.s.one("select path from sessions")[0], d["path"])

    def test_last_per_client_then_telegram_and_draft(self):
        for sid, h, stamp in (("x", "codex", 1), ("b", "codex", 2), ("oc", "opencode", 3)):
            p = self.project / sid
            p.mkdir()
            catalog.register(self.s, (sid, h, str(p), "m", "same", stamp))
        self.assertEqual(properties.defaults(self.s, "codex")["path"], str(self.project / "b"))
        touch(self.s, "x", False)
        selected = properties.config(self.app, "codex")
        self.assertEqual(selected["path"], str(self.project / "x"))
        (self.project / "x").rmdir()
        self.assertEqual(properties.config(self.app, "codex"), selected)
        self.assertTrue(properties.check(self.s, selected))
        self.assertEqual(properties.defaults(self.s, "opencode")["path"], str(self.project / "oc"))

    def test_files_isolated_and_symlink(self):
        one = self.project / "One"
        one.mkdir()
        doc = self.project / "test.txt"
        doc.write_text("test")
        self.assertRaises(ValueError, outgoing, doc, one)
        self.assertRaises(ValueError, outgoing, one / ".." / doc.name, one)
        if os.name == "posix":
            (one / "escape").symlink_to(doc)
            self.assertRaises(ValueError, outgoing, one / "escape", one)
            other = self.project / "one"
            other.mkdir()
            self.s.put("private:" + str(one), True)
            self.assertFalse(catalog.visible(self.s, "", one))
            self.assertTrue(catalog.visible(self.s, "", other))

    def test_busy_or_unreadable_codex(self):
        self.assertFalse(
            system_paths.codex_available(
                {"path": str(self.project / "missing"), "status": {"type": "idle"}}
            )
        )
        self.assertFalse(system_paths.codex_available({"path": "x", "status": {"type": "active"}}))
