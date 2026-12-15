import json
from unittest.mock import Mock, patch

from harness_bridge.catalog import ROOT
from harness_bridge import properties
from harness_bridge.stats import App
from harness_bridge.store import Store
from tests.test_store import Case, message


class ButtonReceipts(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.app = App(self.s, 1)
        self.app.receive([])
        self.app.action = Mock()

    def card(self, edit=True, action=("create", "demo")):
        self.app.edit = 101 if edit else None
        self.app.say("Choose", [("Create", *action)], menu=True)
        self.row = self.s.claim()
        keys = json.loads(self.row["body"])["reply_markup"]["inline_keyboard"]
        self.key = keys[0][0]["callback_data"]

    def tap(self, i, mid=101, owner=1):
        callback = {"id": str(i), "data": self.key, "from": {"id": owner},
                    "message": message(mid)["message"]}
        self.s.atomic(self.app.receive, [dict(update_id=i, callback_query=callback)])

    def confirm(self):
        self.s.atomic(self.s.receipt, self.row, dict(message_id=101))

    def test_tap_before_edit_receipt_is_not_lost(self):
        self.card()
        self.tap(1)
        self.app.pump()
        self.app.action.assert_not_called()
        self.confirm()
        self.app.pump()
        self.app.action.assert_called_once_with("create", "demo")

    def test_early_double_tap_consumes_only_one_action(self):
        self.card(edit=False)
        self.tap(1)
        self.tap(2)
        self.app.pump()
        self.confirm()
        self.app.pump()
        self.app.action.assert_called_once_with("create", "demo")
        self.assertEqual(self.s.one("select count(*) from inbox where state='done'")[0], 2)

    def test_wrong_message_or_owner_does_not_run(self):
        self.card(edit=False)
        self.tap(1, mid=102)
        self.tap(2, owner=2)
        self.app.pump()
        self.confirm()
        self.app.pump()
        self.app.action.assert_not_called()

    def test_missing_receipt_times_out(self):
        self.card()
        self.tap(1)
        self.app.pump()
        self.t += 9
        self.app.pump()
        self.assertEqual(self.s.one("select state from inbox")[0], "done")
        self.confirm()
        self.app.pump()
        self.app.action.assert_not_called()

    def test_blocked_begin_leaves_input_for_next_cycle(self):
        self.card()
        self.confirm()
        self.tap(1)
        other = Store(self.folder)
        self.addCleanup(other.db.close)
        self.s.sql("pragma busy_timeout=30")
        other.sql("begin immediate")
        try:
            self.app.pump()
            self.assertEqual(self.s.one("select state from inbox")[0], "new")
        finally:
            other.sql("rollback")
        self.app.pump()
        self.app.action.assert_called_once_with("create", "demo")

    def test_create_real_draft_once_after_two_taps(self):
        del self.app.action
        draft = dict(properties.defaults(self.s, "codex"), path=str(ROOT), model="test-model")
        self.s.put("draft:codex", draft)
        self.card(action=("property", "codex", draft["rev"], "create", None))
        self.tap(1)
        self.tap(2)
        self.app.pump()
        self.assertIsNone(self.s.one("select 1 from sessions"))
        self.confirm()
        with patch.object(properties, "options", return_value={"test-model": []}):
            self.app.pump()
        self.assertEqual(self.s.one("select count(*) from sessions where model='test-model'")[0], 1)
        self.assertIsNone(self.s.one("select 1 from jobs"))

    def test_expired_button_stays_expired_after_receipt(self):
        self.card()
        self.tap(1)
        self.app.pump()
        self.s.sql("update buttons set expires=?", self.t)
        self.confirm()
        self.app.pump()
        self.app.action.assert_not_called()
        self.assertEqual(self.s.one("select state from inbox")[0], "done")

    def test_pause_between_tap_and_receipt(self):
        self.card()
        self.tap(1)
        self.app.pump()
        self.app.pause(True)
        self.confirm()
        self.app.pump()
        self.app.action.assert_not_called()
        self.assertEqual(self.s.one("select state from inbox")[0], "ignored")
