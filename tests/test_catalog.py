from harness_bridge.catalog import *
from tests.test_route import Routing
import unittest


class Paths(unittest.TestCase):
    def test_outside(self):
        for p in (
            str(ROOT) + "2",
            str(ROOT / ".."),
            str(ROOT / ".git"),
            r"\\host\AI",
            str(ROOT / "fixture_secret.md"),
            str(ROOT / "a:b"),
        ):
            with self.assertRaises((ValueError, OSError)):
                project(p)
        self.assertEqual(project(ROOT), ROOT)


class Menu(Routing):
    def test_create(self):
        self.r = Catalog(self.s, 1)
        self.t += 900
        self.feed("/codex hello")
        j = self.last()["id"]
        self.r.more("create", "codex", str(ROOT), j, None, "model · high")
        self.assertTrue(self.last()["sid"].startswith("new-"))
        self.assertEqual(self.last()["state"], "ready")
        self.assertEqual(self.session_model(), "model · high")

    def session_model(self):
        return self.r.session(self.last()["sid"])["model"]
