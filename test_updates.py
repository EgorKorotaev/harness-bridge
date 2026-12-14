import io
import json
from unittest.mock import patch, Mock
import tarfile
import zipfile

from stats import App
from test_store import Case
import updates


class Updates(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.app = App(self.s, 1)
        self.offer = dict(number="0.1.1", digest="sha256:" + "a" * 64, notes="plain <b>text</b>")

    def get_offer(self):
        updates.offer(self.s, self.offer)
        msg = self.s.claim()
        body = json.loads(msg["body"])
        self.assertNotIn("parse_mode", body)
        self.s.atomic(self.s.receipt, msg, dict(message_id=55))
        return body

    def choose(self, action):
        item = self.s.get("release_offer")
        self.app.edit = 55
        updates.choose(self.app, item["number"], item["token"], action)

    def test_source_links_only(self):
        with patch("updates.installation", return_value=None):
            self.assertNotIn("reply_markup", self.get_offer())
            updates.offer(self.s, self.offer)
            self.assertFalse(self.s.claim())
            self.choose("install")
            self.assertNotEqual(self.s.get("release_offer")["state"], "download")

    def test_version_owner_and_replay(self):
        with patch("updates.installation", return_value=self.folder):
            self.assertIn("reply_markup", self.get_offer())
            item = self.s.get("release_offer")
            self.app.edit = 55
            for number, token, owner in [
                ("0.1.2", item["token"], 1),
                ("0.1.1", "stale", 1),
                ("0.1.1", item["token"], 2),
            ]:
                self.app.owner = owner
                updates.choose(self.app, number, token, "install")
                self.assertEqual(self.s.get("release_offer")["state"], "offered")
            self.app.owner = 1
            self.choose("install")
            self.choose("skip")
            self.assertEqual(self.s.get("release_offer")["state"], "download")
            with patch("updates.stage", side_effect=OSError):
                updates.step(self.s)
            self.assertEqual(self.s.get("release_offer")["state"], "failed")

    def test_defer_skip_persist(self):
        with patch("updates.installation", return_value=self.folder):
            self.get_offer()
            self.choose("later")
            self.s.atomic(self.s.recover, 1)
            with patch("updates.latest", return_value=self.offer) as fetch:
                updates.step(self.s)
                fetch.assert_not_called()
                self.t += updates.DAY + 1
                updates.step(self.s)
                fetch.assert_called_once()
            self.choose("skip")
            self.s.atomic(self.s.recover, 1)
            updates.offer(self.s, self.offer)
            self.assertEqual(self.s.get("release_offer")["state"], "skipped")
            updates.offer(self.s, dict(self.offer, number="0.1.2"))
            self.assertEqual(self.s.get("release_offer")["number"], "0.1.2")

    def test_rollback_and_success(self):
        f = self.folder / "current"
        f.write_text("0.1.0\n", encoding="ascii")
        start = Mock(side_effect=[False, True, True])
        self.assertEqual(updates.switch(self.folder, "0.1.1", start), "0.1.0")
        self.assertEqual(f.read_text().strip(), "0.1.0")
        self.assertEqual(updates.switch(self.folder, "0.1.1", start), "0.1.1")
        self.assertEqual(f.read_text().strip(), "0.1.1")

    def test_archive_validation(self):
        archive = self.folder / "package"

        def pack(name):
            if updates.WINDOWS:
                with zipfile.ZipFile(archive, "w") as z:
                    z.writestr(name, b"payload")
            else:
                with tarfile.open(archive, "w:gz") as t:
                    info = tarfile.TarInfo(name)
                    info.size = 7
                    t.addfile(info, io.BytesIO(b"payload"))

        for path in ("../escape", "/outside", "versions/0.1.1/../escape"):
            pack(path)
            self.assertRaises(
                ValueError, updates.unpack, archive, self.folder / "candidate", "0.1.1"
            )
        with patch("updates.urlopen", return_value=io.BytesIO(b"broken")):
            self.assertRaises(ValueError, updates.download, self.offer, self.folder / "payload")

    def test_active_job_defers_apply(self):
        self.s.put("release_offer", dict(self.offer, state="staged", owner=1, token="fixture"))
        self.s.sql("insert into jobs(id,sid,state) values('j','s','running')")
        with (
            patch("updates.installation", return_value=self.folder),
            patch("updates.spawn") as start,
        ):
            updates.step(self.s)
            start.assert_not_called()
        self.assertEqual(self.s.get("release_offer")["state"], "staged")
