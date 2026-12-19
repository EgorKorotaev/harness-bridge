"""Opt-in Telegram Bot API rich posts. Ordinary replies still use the normal renderer."""

from html import unescape
from html.parser import HTMLParser

from harness_bridge.catalog import safe

FORMATS = {"text": None, "rich_html": "html", "rich_markdown": "markdown"}

DESCRIPTION = (
    "Explicit one-off delivery to the paired Telegram owner only. Use kind=requested and text. "
    "format=text (default) sends regular messages. For an article use rich_html with raw "
    "<h1>, <p>, <table><tr><th>...</th></tr></table>, <details><summary>...</summary>...</details>, "
    '<pre>, <a href="https://...">; or rich_markdown for GitHub Markdown, pipe tables and code fences. '
    "Use one format per post, no enclosing code fence, up to 32768 text characters and 500 blocks. "
    "No local uploads via text. For an explicitly requested future delivery use kind=defer first, "
    "then kind=requested with its request_id and final text. No intermediate alerts or delegation. "
    "source_id may identify an already delivered result."
)

GUIDE = (
    "\nЕсли владелец просит отдельно прислать статью в личку Telegram, используй notify один раз "
    "с kind=requested и format=rich_html (заголовки, <table>, <details><summary>…</summary>…</details>) "
    "или rich_markdown (Markdown с таблицами). В text передай саму статью без внешнего блока кода. "
    "Лимит 32 768 знаков и 500 блоков. В ответе не дублируй отправленную статью."
)


def article_format(args, owner):
    key = args.get("format", "text")
    if not isinstance(key, str) or key not in FORMATS:
        raise ValueError("Unknown Telegram format")
    if key == "text":
        return None
    if not owner or args.get("kind", "requested") != "requested":
        raise PermissionError("Rich messages require an owner-requested delivery")
    if not isinstance(args.get("text"), str) or not args["text"].strip():
        raise ValueError("Empty article")
    # Do this before recording the notice. Filtering a raw HTML string alone can
    # redact an opening tag instead of the value inside it.
    source = args["text"]
    if source != safe(source) or unescape(source) != safe(unescape(source)):
        raise ValueError("Sensitive article")
    if key == "rich_html":
        visible = readable({"html": source})
    else:
        from harness_bridge.output import spans

        visible, _ = spans(source)
    if visible != safe(visible):
        raise ValueError("Sensitive article")
    return FORMATS[key]


class _Plain(HTMLParser):
    """Readable fallback only for an explicit Bot API rejection."""

    def __init__(self):
        super().__init__()
        self.parts = []
        self.href = ""

    def handle_starttag(self, tag, attrs):
        if tag in (
            "p",
            "br",
            "blockquote",
            "div",
            "aside",
            "li",
            "tr",
            "summary",
            "pre",
            "details",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
        ):
            self.parts.append("\n")
        elif tag in ("th", "td"):
            self.parts.append("  ")
        elif tag == "a":
            self.href = dict(attrs).get("href") or ""

    def handle_endtag(self, tag):
        if tag == "a" and self.href.startswith(("https://", "http://")):
            self.parts.append(" (" + self.href + ")")
            self.href = ""
        elif tag in ("summary", "tr", "pre", "p", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def readable(rich):
    if "markdown" in rich:
        return rich["markdown"]
    parser = _Plain()
    parser.feed(rich["html"])
    parser.close()
    return "".join(parser.parts).strip() or rich["html"]
