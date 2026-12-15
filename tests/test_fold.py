import re
import unittest
from html import unescape

from harness_bridge.output import pages, spans, visible_size


class CodeAndDetails(unittest.TestCase):
    def test_commands_and_details(self):
        lead = "Статус проверки. Сервисы снова доступны.\n\n"
        detail = "Подробности проверки и результаты замеров. " * 16
        for voice in (False, True):
            for command in ("В меню есть `/goal` и `/pc`.", "```sh\nrun --test\n```"):
                for parts in ((detail, command), (command, detail)):
                    text = lead + "\n\n".join(parts)
                    (result,) = pages(text, "", voice=voice)
                    self.assertLessEqual(visible_size(result), 1024)
                    self.assertEqual(result.count("<blockquote expandable>"), 1)
                    block = result.split("<blockquote expandable>")[1].split("</blockquote>")[0]
                    self.assertIn("Подробности", block)
                    self.assertNotIn("<code>", block)
                    self.assertNotIn("<pre>", block)
                    self.assertEqual(unescape(re.sub("<[^>]+>", "", result)), spans(text)[0])

    def test_short_and_code_only(self):
        for text in ("Смотри `/pc`.", "```\n" + "echo ok\n" * 100 + "```"):
            (result,) = pages(text, "")
            self.assertNotIn("<blockquote expandable>", result)
