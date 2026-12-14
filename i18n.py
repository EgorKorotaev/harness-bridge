"""Translate interface strings only. Model output and prompts bypass this module."""

from functools import lru_cache
import json
from pathlib import Path
from string import Formatter

LOCALES = Path(__file__).with_name("locales")


@lru_cache
def catalog(lang):
    return json.loads((LOCALES / (lang + ".json")).read_text("utf-8"))


def validate():
    def fields(text):
        return sorted(field for _, field, _, _ in Formatter().parse(text) if field is not None)

    a, b = catalog("ru"), catalog("en")
    if a.keys() != b.keys():
        raise ValueError(sorted(set(a) ^ set(b)))
    for key in a:
        if not b[key].strip() or fields(a[key]) != fields(b[key]):
            raise ValueError(key)


def current(s):
    override = s.get("language", "auto")
    if override in ("ru", "en"):
        return override
    return s.get("telegram_language", "ru" if not s.get("bot_id") else "en")


def observe(s, sender):
    lang = str(sender.get("language_code") or "").lower().split("-")[0]
    value = "ru" if lang == "ru" else "en"
    if s.get("bot_id") and s.get("telegram_language") != value:
        s.put("telegram_language", value)


def tr(s, key, **args):
    return catalog(current(s))[key].format(**args)


@lru_cache
def translations():
    en = catalog("en")
    return {ru: en[key] for key, ru in catalog("ru").items()}


def label(text, lang):
    if lang == "ru" or not text:
        return text
    table = translations()
    if text in table:
        return table[text]
    for prefix in (
        "🧠 ",
        "🌐 ",
        "✏️ ",
        "🔑 ",
        "🎙 ",
        "🧹 ",
        "🤖 ",
        "🎯 ",
        "‹ ",
        "⚙ ",
        "💬 ",
        "📂 ",
        "📡 ",
        "＋ ",
        "🔍 ",
        "📖 ",
    ):
        if text.startswith(prefix) and text[len(prefix) :] in table:
            return prefix + table[text[len(prefix) :]]
    return text


def ui_text(s, text):
    lang = current(s)
    if lang == "ru":
        return text
    if text in translations():
        return translations()[text]
    # Match complete UI labels. Never replace a substring inside user content.
    return "\n".join(label(line, lang) for line in text.split("\n"))


def fragment(source, text):
    lang = source if isinstance(source, str) else current(source)
    if lang == "ru" or not text.strip():
        return text
    before = text[: len(text) - len(text.lstrip())]
    after = text[len(text.rstrip()) :]
    return before + label(text.strip(), lang) + after


if __name__ == "__main__":
    validate()
    print(len(catalog("en")), "keys")
