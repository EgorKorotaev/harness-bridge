import json
from unittest.mock import patch

from harness_bridge.catalog import ROOT, register, ranked_models
from harness_bridge.clients import Offline
from harness_bridge.stats import App
from tests.test_store import Case, message


class Picker(Case):
    def setUp(self):
        super().setUp()
        self.a = App(self.s, 1)
        self.a.receive([])
        self.names = [
            "provider/z",
            "sample/a",
            "sample/mlfix-512k",
            "provider/b",
            "sample/c",
        ]
        self.path = str(ROOT)

    def test_usage(self):
        def row(name, ts):
            return dict(
                id=name,
                model=dict(id=name, providerID="sample"),
                location=dict(directory=self.path),
                time=dict(busy=ts),
            )

        self.s.put("private:a", True)
        with patch(
            "harness_bridge.catalog.oc",
            return_value=dict(
                data=[row("a", 9000), row("c", 1000), row("mlfix-512k", 4000), row("missing", 6000)]
            ),
        ):
            self.assertEqual(
                ranked_models(self.s, self.names), [self.names[i] for i in [2, 4, 0, 1, 3]]
            )

    def test_offline(self):
        with patch("harness_bridge.catalog.oc", side_effect=Offline()):
            self.assertEqual(
                ranked_models(self.s, self.names), [self.names[i] for i in [0, 1, 2, 3, 4]]
            )

    def send(self, i, text):
        self.a.receive([message(i, text, date=self.t)])
        self.a.pump()
        return json.loads(
            self.s.one("select body from outbox where method='sendMessage' order by id desc")[0]
        )["text"]

    def test_search(self):
        from harness_bridge import properties

        with (
            patch("harness_bridge.catalog.models", return_value=[(n, []) for n in self.names]),
            patch("harness_bridge.catalog.oc", return_value=dict(data=[])),
        ):
            properties.sheet(self.a, "opencode", "model", 0, "512K MLfix")
            text = json.loads(self.s.claim()["body"])["text"]
            self.assertIn("sample/mlfix-512k", text)
            self.assertNotIn("provider/z", text)
            properties.sheet(self.a, "opencode", "model", 0, "missing")
            self.assertIn("Модель · 0", json.loads(self.s.claim()["body"])["text"])
            self.assertIsNone(self.s.one("select 1 from jobs"))

    def test_expired_search(self):
        self.s.put("ui_input:17", dict(expires=self.t - 1, model="opencode", job=None))
        self.a.receive([message(1, "model", reply_to_message={"message_id": 17}, date=self.t)])
        self.a.pump()
        self.assertIn("устарела", json.loads(self.s.claim()["body"])["text"])

    def test_no_archived_target(self):
        register(self.s, ("old", "opencode", self.path, "model", "old", 1))
        self.s.put("archived:old", True)
        self.s.sql("insert into jobs values('j',1,5,'old','opencode','held','{}',null,1,null)")
        self.a.dispatch("j", "old")
        self.assertEqual(self.a.job("j")["state"], "held")
        self.assertFalse(self.a.live)
