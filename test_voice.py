import test_engine
from voice import Voice
from transport import drain
from unittest.mock import patch, Mock
import json


class Audio(test_engine.Events):
    def test_text_button_survives_reload(self):
        s = self.s
        r = Voice(s, 1)
        s.put("voice", "voice")
        r.deliver(r.job("a"), "Текст ответа<voice>Голос</voice>", {}, True)
        row = s.claim()
        key = json.loads(row["body"])["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        s.atomic(s.receipt, row, dict(message_id=195))
        r.say("Права", [("Разрешить", "grant", "a", "full", 0, 0)])
        s.atomic(s.receipt, s.claim(), dict(message_id=196))
        s.atomic(s.recover)
        self.assertIsNone(s.one("select 1 from buttons where mid=196"))
        r.pause(True)
        r.pause(False)
        cb = dict(id="test", data=key, message=dict(message_id=195))
        s.atomic(r.callback, cb)
        s.atomic(r.callback, cb)
        rows = list(s.sql("select body from outbox where method='sendMessage' and state='ready'"))
        self.assertEqual(len(rows), 1)
        self.assertIn("Текст ответа", json.loads(rows[0][0])["text"])
        self.assertFalse(s.one("select 1 from outbox where method='sendVoice' and state='ready'"))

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
        self.assertIn("Полный текст", str(json.loads(rows[0][1])))
        self.s.sql("update sessions set model='different'")
        r.more("fulltext", "a")
        text = json.loads(self.s.one("select body from outbox where method='sendMessage'")[0])[
            "text"
        ]
        self.assertIn("/menu", text)
        self.assertNotIn("different", text)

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
        with patch("transport.synth", side_effect=RuntimeError) as synth:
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
