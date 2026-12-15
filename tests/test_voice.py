from tests import test_engine
from harness_bridge.voice import Voice
from harness_bridge.transport import drain
from unittest.mock import patch, Mock
import json


class Audio(test_engine.Events):
    def test_no_fulltext_after_delivery(self):
        s = self.s
        r = Voice(s, 1)
        s.put("voice", "voice")
        r.deliver(r.job("a"), "MainAnswer<voice>SpokenAnswer</voice>", {}, True)
        row = s.claim()
        self.assertNotIn("reply_markup", json.loads(row["body"]))
        s.atomic(s.receipt, row, dict(message_id=195))
        s.atomic(s.recover)
        self.assertFalse(s.one("select 1 from buttons where mid=195"))
        saved = str(list(s.db.iterdump()))
        self.assertNotIn("MainAnswer", saved)
        self.assertNotIn("SpokenAnswer", saved)
        self.assertEqual(s.one("select sid from routes where mid=195")[0], "a")

    def test_no_speak_button(self):
        s = self.s
        r = Voice(s, 1)
        s.put("voice", "text")
        r.deliver(r.job("a"), "Текст", {}, True)
        s.atomic(s.receipt, s.claim(), dict(message_id=195))
        self.t += 86399
        s.atomic(s.recover)
        self.assertFalse(s.one("select 1 from buttons where mid=195"))
        self.t += 1
        s.atomic(s.recover)
        self.assertFalse(s.one("select 1 from buttons where mid=195"))

    def test_only_voice_inline(self):
        self.s.put("voice", "voice")
        r = Voice(self.s, 1)
        r.deliver(r.job("a"), "Попробуй `/menu` или `/access`.<voice>Готово</voice>", {}, True)
        rows = list(self.s.sql("select method,body from outbox"))
        self.assertEqual([x[0] for x in rows], ["sendVoice"])
        self.assertNotIn("reply_markup", json.loads(rows[0][1]))
        self.assertIn("/menu", json.loads(rows[0][1])["_text"])

    def test_opencode_caption_and_link(self):
        self.s.put("voice", "voice")
        self.s.sql("update sessions set h='opencode',model='panel/qwen · low'")
        r = Voice(self.s, 1)
        r.deliver(
            r.job("a"), "Пояснение [сайт](https://example.org/a)<voice>Привет</voice>", {}, True
        )
        voice, link = [
            json.loads(row[0]) for row in self.s.sql("select body from outbox order by id")
        ]
        self.assertIn("panel/qwen · low", voice["caption"])
        self.assertIn("https://example.org/a", link["text"])
        self.assertNotIn("Пояснение", link["text"])

    def test_priority(self):
        r = Voice(self.s, 1)
        body = dict(files=[], text="")
        self.assertEqual(r.mode("a", body), "both")
        self.s.put("voice:a", "mirror")
        self.assertEqual(r.mode("a", body), "text")
        self.assertEqual(
            r.mode("a", dict(body, files=[dict(kind="voice")], text="подпись")), "voice"
        )
        self.s.put("walk", self.t + 900)
        self.assertEqual(r.mode("a", body), "text")
        self.s.put("except:a", True)
        self.assertEqual(r.mode("a", body), "text")
        self.assertEqual(r.mode("a", dict(body, text="голосом")), "voice")
        self.s.put("except:a", False)
        self.t += 901
        self.assertEqual(r.mode("a", body), "text")

    def test_fallback(self):
        bot = Mock(owner=1)
        bot.call.return_value = dict(message_id=7)
        r = Voice(self.s, 1)
        self.s.put("voice", "voice")
        r.deliver(r.job("a"), "Текст<voice>Привет</voice>", {}, True)
        with patch("harness_bridge.transport.synth", side_effect=RuntimeError) as synth:
            while drain(self.s, bot):
                pass
            self.assertEqual(synth.call_count, 1)
        self.assertEqual(bot.call.call_count, 1)
        self.assertEqual(self.s.one("select sid from routes where mid=7")[0], "a")

    def test_artifact(self):
        self.s.put("voice", "voice")
        r = Voice(self.s, 1)
        r.deliver(
            r.job("a"), "Текст\n```\n" + ("cmd " * 3000) + "\n```\n<voice>Коротко</voice>", {}, True
        )
        rows = list(self.s.sql("select method,body from outbox"))
        self.assertEqual(json.loads(rows[0][1])["_speech"], "Коротко")
        self.assertGreater(len(rows), 2)
        self.assertEqual(sum(m == "sendVoice" for m, b in rows), 1)
