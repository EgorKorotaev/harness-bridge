import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

from harness_bridge.archive import notify
from harness_bridge.catalog import register
from harness_bridge.clients import ROOT, Offline
from harness_bridge.transport import drain

from tests.test_store import Case


class RichDelivery(Case):
    def setUp(self):
        super().setUp()
        self.s.put("owner", 1)
        self.bot = Mock(owner=1)
        self.bot.call.return_value = {"message_id": 300}

    def send(self, body, harness="codex", **opts):
        self.row = (harness, harness, str(ROOT), "fixture", "QA", 1)
        register(self.s, self.row)
        return self.s.atomic(
            notify, self.s, self.row, "notify", dict(text=body, **opts)
        )

    def test_long_html_is_one_owner_message_with_a_reply_route(self):
        html = (
            "<h1>Title</h1><p>" + "Ы" * 4600 + "</p>"
            "<details><summary>Test</summary><table><tr><td>A</td></tr></table></details>"
        )
        self.assertEqual(self.send(html, format="rich_html"), "queued")
        self.assertEqual(self.s.one("select count(*) from outbox")[0], 1)
        self.assertTrue(drain(self.s, self.bot))
        self.bot.call.assert_called_once_with(
            "sendRichMessage",
            chat_id=1,
            rich_message={"html": html},
            disable_notification=True,
        )
        self.assertEqual(self.s.one("select sid from routes where mid=300")[0], "codex")
        self.assertFalse(drain(self.s, self.bot))

    def test_markdown_and_deferred_dedup(self):
        key = self.send("", "opencode", kind="defer")["request_id"]
        body = "# Results\n\n| A | B |\n|---|---|\n| 1 | 2 |"
        for state in ("queued", "already queued"):
            self.assertEqual(
                self.send(body, "opencode", format="rich_markdown", request_id=key),
                state,
            )
        drain(self.s, self.bot)
        self.bot.call.assert_called_once_with(
            "sendRichMessage",
            chat_id=1,
            rich_message={"markdown": body},
            disable_notification=True,
        )

    def test_plain_stays_plain(self):
        self.send("**short**")
        drain(self.s, self.bot)
        self.assertEqual(self.bot.call.call_args.args[0], "sendMessage")
        self.assertNotIn("rich_message", self.bot.call.call_args.kwargs)

    def test_instruction_in_telegram_not_native(self):
        from harness_bridge.archive import Archive

        app = Archive(self.s, 1)
        job = {"id": "fixture", "sid": "s", "h": "codex"}
        for native in (True, False):
            job["body"] = json.dumps({"text": "Example", "files": [], "native": native})
            message, _ = app.prepare(job)
            self.assertEqual("rich_html" in message, not native)
            self.assertEqual("rich_markdown" in message, not native)

    def test_explicit_rejection_rechecks_owner_before_fallback_delivery(self):
        self.send("<p>Test</p>", format="rich_html")
        self.bot.call.side_effect = Offline("sendRichMessage HTTP 400")
        drain(self.s, self.bot)
        self.bot.owner = 2
        drain(self.s, self.bot)
        self.assertEqual(self.bot.call.call_count, 1)

    def test_retry_after_does_not_convert_to_plain(self):
        from harness_bridge.clients import RetryAfter

        self.send("# Test", format="rich_markdown")
        self.bot.call.side_effect = [RetryAfter(2), {"message_id": 45}]
        drain(self.s, self.bot)
        self.t += 3
        drain(self.s, self.bot)
        self.assertEqual(
            [x.args[0] for x in self.bot.call.call_args_list],
            ["sendRichMessage", "sendRichMessage"],
        )

    def test_format_checks_and_privacy(self):
        for opts in ({"format": "xml"}, {"format": "rich_html", "kind": "progress"}):
            with self.assertRaises((ValueError, PermissionError)):
                self.send("x", **opts)
        for fmt, secret in (
            ("rich_markdown", "A token=private-text"),
            ("rich_html", "<p>token=<code> private-text </code></p>"),
            ("rich_html", "<p>to<b>ken</b>&#61;private-text</p>"),
        ):
            with self.assertRaises(ValueError):
                self.send(secret, format=fmt)
        self.assertIsNone(self.s.one("select body from outbox"))
        self.send("ordinary notice", format="rich_markdown")
        self.s.put("private:codex", True)
        drain(self.s, self.bot)
        self.bot.call.assert_not_called()

    def test_ambiguous_network_failure_does_not_send_twice(self):
        self.send("<p>hi</p>", format="rich_html")
        self.bot.call.side_effect = Offline("timeout")
        drain(self.s, self.bot)
        self.assertEqual(self.s.one("select state from outbox")[0], "unknown")
        self.assertEqual(self.bot.call.call_count, 1)

    def test_rejected_format_falls_back_to_readable_pages(self):
        self.send(
            "<h1>Title</h1><p>" + "x" * 4500 + "</p><pre>**End**</pre>",
            format="rich_html",
        )
        self.bot.call.side_effect = [
            Offline("sendRichMessage HTTP 400"),
            {"message_id": 41},
            {"message_id": 42},
        ]
        for _ in range(3):
            drain(self.s, self.bot)
        sent = self.bot.call.call_args_list
        self.assertEqual(
            [x.args[0] for x in sent], ["sendRichMessage", "sendMessage", "sendMessage"]
        )
        self.assertIn("Title", sent[1].kwargs["text"])
        self.assertIn("**End**", sent[-1].kwargs["text"])
        self.assertNotIn("&lt;h1", sent[1].kwargs["text"])
        self.assertEqual(self.s.one("select sid from routes where mid=42")[0], "codex")

    def test_cleanup_prevents_late_fallback(self):
        self.send("<p>hi</p>", format="rich_html")
        row = self.s.one("select id from outbox")
        self.s.put("closed_outbox:codex", row["id"])
        self.bot.call.side_effect = Offline("sendRichMessage HTTP 400")
        drain(self.s, self.bot)
        self.assertFalse(self.s.one("select 1 from outbox where state='ready'"))

    def test_model_sees_format_in_schema(self):
        import harness_bridge.archive as source

        script = Path(source.__file__).with_name("mcp.py")
        for client in ("codex", "opencode"):
            req = json.dumps({"id": 1, "method": "tools/list"})
            out = subprocess.check_output(
                [sys.executable, "-B", str(script), client],
                input=(req + "\n").encode(),
                timeout=12,
            )
            tools = json.loads(out)["result"]["tools"]
            notify_tool = next(t for t in tools if t["name"] == "notify")
            self.assertIn("details", notify_tool["description"])
            self.assertEqual(
                notify_tool["inputSchema"]["properties"]["format"]["enum"],
                ["text", "rich_html", "rich_markdown"],
            )
