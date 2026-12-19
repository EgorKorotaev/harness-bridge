from harness_bridge.i18n import fragment
from datetime import datetime, timezone, timedelta
from html import escape, unescape
from bisect import bisect_right
import unicodedata
import re
import mistune
from harness_bridge.catalog import safe

MSK = timezone(timedelta(hours=3))


def time_msk(ts):
    return datetime.fromtimestamp(ts, MSK).strftime("%d.%m %H:%M")


def window_detail(window):
    if not window.get("at"):
        return ""
    limit, used = window["limit"], window["measured"]
    details = f"Свободно {max(0, limit - used):,} из {limit:,}".replace(",", " ")
    if window.get("compactionTrigger"):
        details += f" · до сжатия {max(0, window['compactionTrigger'] - used):,}".replace(",", " ")
    return details + " · " + time_msk(window["at"])


def header(ses, m):
    from pathlib import Path

    usage = m.get("usage") or {}
    window = m.get("window") or {}
    limit = usage.get("modelContextWindow") or window.get("limit")
    last = usage.get("last") or {}
    used = last.get("totalTokens", window.get("measured"))
    from harness_bridge import drivers

    name = drivers.title(ses["h"])
    base = Path(ses["path"]).name if "path" in ses.keys() else ses["title"]
    title = escape(safe(f"{name} · {base[:72]}"))
    model = escape(safe(str(m.get("model") or ses["model"] or "—")[:110]))
    lines = [f"<b>{m.get('badge', '')} {title}</b>", f"<code>{model}</code>"]
    details = []
    if limit and used is not None:
        pct = 100 * used / limit
        color = "🔴" if pct >= 90 else "🟡" if pct >= 75 else "🟢"
        short = f"{used / 1000:.1f}".removesuffix(".0") + "k" if used >= 1000 else str(used)
        lines[1] += f"  {color} {short} · {pct:.0f}%"
        details.append(
            f"{fragment(m.get('lang', 'ru'), 'Контекст · ')}{used:,}{fragment(m.get('lang', 'ru'), ' из ')}{limit:,}".replace(
                ",", " "
            )
        )
        details.append(
            f"{fragment(m.get('lang', 'ru'), 'Свободно · ')}{max(0, limit - used):,}".replace(
                ",", " "
            )
        )
        if window.get("compactionTrigger"):
            details.append(
                f"{fragment(m.get('lang', 'ru'), 'До сжатия · ')}{max(0, window['compactionTrigger'] - used):,}".replace(
                    ",", " "
                )
            )
    for k in ("primary", "secondary"):
        w = (m.get("limits") or {}).get(k)
        if w and w.get("usedPercent") is not None:
            minutes = w.get("windowDurationMins")
            period = (
                f"{minutes // 60}{fragment(m.get('lang', 'ru'), ' ч')}"
                if minutes and minutes % 60 == 0
                else f"{minutes}{fragment(m.get('lang', 'ru'), ' мин')}"
                if minutes
                else fragment(m.get("lang", "ru"), "Квота")
            )
            details.append(
                f"{period}{fragment(m.get('lang', 'ru'), ' · осталось ')}{100 - w['usedPercent']:g}%"
            )
    for key, label in (("inputTokens", "Вход"), ("outputTokens", "Выход")):
        if key in last:
            shown = (
                "Output"
                if m.get("lang") == "en" and key == "outputTokens"
                else fragment(m.get("lang", "ru"), label)
            )
            details.append(f"{shown} · {last[key]}")
    if m.get("duration") is not None:
        details.append(
            f"{fragment(m.get('lang', 'ru'), 'Время · ')}{m['duration']}{fragment(m.get('lang', 'ru'), ' с')}"
        )
    if details:
        lines.append("<blockquote expandable>" + escape("\n".join(details)) + "</blockquote>")
    return "\n".join(lines)


def chunks(text, budget):
    # Split the raw Unicode before escaping so entities and tag pairs stay intact.
    start = 0
    size = 0
    for i, c in enumerate(text):
        n = len(escape(c, quote=False)) + (ord(c) > 65535)
        if size + n > budget:
            yield text[start:i]
            start = i
            size = 0
        size += n
    if start < len(text):
        yield text[start:]


def segments(nodes, style=""):
    for node in nodes:
        kind = node["type"]
        tag = {
            "strong": "b",
            "heading": "b",
            "emphasis": "i",
            "codespan": "code",
            "block_code": "pre",
            "block_quote": "blockquote expandable",
        }.get(kind, style)
        if kind == "link":
            url = node["attrs"]["url"]
            if re.match("^https?://", url) and len(url) < 512:
                tag = 'a href="' + escape(url) + '"'
        if kind == "list" and node.get("attrs", {}).get("ordered"):
            for number, item in enumerate(node.get("children", []), node["attrs"].get("start", 1)):
                yield str(number) + ". ", ""
                yield from segments(item.get("children", []), style)
                yield "\n", ""
            continue
        if kind == "list_item":
            yield "• ", ""
        if "raw" in node:
            yield node["raw"], tag
        else:
            yield from segments(node.get("children", []), tag)
        if kind in (
            "paragraph",
            "heading",
            "blank_line",
            "linebreak",
            "softbreak",
            "list_item",
            "block_code",
        ):
            yield "\n", ""


def units(s):
    return len(s.encode("utf-16-le")) // 2


def visible_size(html):
    return units(unescape(re.sub(r"<[^>]*>", "", html)))


def spans(text):
    runs = []
    plain = []
    pos = 0
    for raw, tag in segments(mistune.create_markdown(renderer="ast")(safe(text))):
        if not raw:
            continue
        if tag == "blockquote expandable":
            tag = ""
        if runs and runs[-1][2] == tag:
            runs[-1] = (runs[-1][0], pos + len(raw), tag)
        else:
            runs.append((pos, pos + len(raw), tag))
        plain.append(raw)
        pos += len(raw)
    return "".join(plain).rstrip("\n"), runs


def boundary(text, start, end, runs):
    if end >= len(text):
        return len(text)
    for left, right, tag in runs:
        if left >= end:
            break
        if left < end < right and tag.startswith(("code", "pre", "a ")):
            if left > start and units(text[left:right]) <= 3950:
                return left
            if tag in ("pre", "code"):
                i = text.rfind("\n", start, end)
                return i + 1 if i > start else end
    for pattern in (r"\n\n+", r"[.!?…]\s+", r"\n", r"\s"):
        hits = list(re.finditer(pattern, text[start:end]))
        if hits and hits[-1].end() > (end - start) // 3:
            return start + hits[-1].end()
    return end


def formatted(text, runs, start, end, fold):
    result = []
    opened = False
    for left, right, tag in runs:
        if left >= end:
            break
        lo, hi = max(start, left), min(end, right)
        if lo >= hi:
            continue
        if lo < fold < hi:
            result.append(formatted(text, [(lo, fold, tag)], lo, fold, fold))
            lo = fold
        if lo >= fold and not opened:
            result.append("<blockquote expandable>")
            opened = True
        raw = escape(text[lo:hi], quote=False)
        if tag:
            raw = "<" + tag + ">" + raw + "</" + tag.split()[0] + ">"
        result.append(raw)
    if opened:
        result.append("</blockquote>")
    return "".join(result)


def fold_region(text, runs, start, end, fold):
    """Keep copyable code outside the one expandable quote on this page."""
    cursor = max(start, fold)
    if cursor >= end:
        return end, end
    regions = []
    for left, right, tag in runs:
        if left >= end:
            break
        if right <= cursor or tag not in ("pre", "code"):
            continue
        # Keep the whole command line together, including surrounding prose.
        line = text.rfind("\n", cursor, left)
        if line > cursor:
            regions.append((cursor, line))
        after = text.find("\n", right, end)
        if after == -1:
            cursor = end
            break
        cursor = after + 1
    if cursor < end:
        regions.append((cursor, end))
    lo, hi = max(regions, key=lambda span: span[1] - span[0], default=(end, end))
    while lo < hi and text[lo] == "\n":
        lo += 1
    if not text[lo:hi].strip():
        return end, end
    return lo, hi


def pages(text, prefix, voice=False, compact=False, legacy=False, *, literal=False):
    if literal:
        plain = safe(text)
        runs = [(0, len(plain), "")]
    else:
        plain, runs = spans(text)
    if not plain:
        return [prefix]
    positions = [0]
    for ch in plain:
        positions.append(
            positions[-1] + (units(escape(ch, quote=False)) if legacy else 1 + (ord(ch) > 65535))
        )
    # Keep the first meaningful paragraph visible and avoid nesting code inside a quote.
    fold = len(plain)
    if compact:
        fold = 0
    elif units(plain) > 650:
        first = next((m.end() for m in re.finditer(r"\n+", plain) if m.start() >= 32), None)
        fold = first if first and first <= 460 else boundary(plain, 0, 320, runs)
    count = 1
    while True:
        start = 0
        parts = []
        while start < len(plain):
            page = len(parts) + 1
            label = f"\n[{page}/{count}]" if count > 1 else ""
            heading = prefix + "\n\n" if prefix else ""
            limit = 1024 if voice and page == 1 else 4096
            budget = (
                limit - (units(heading) + 128 if legacy else visible_size(heading)) - units(label)
            )
            if budget < 32:
                raise ValueError("header exceeds Telegram limit")
            end = bisect_right(positions, positions[start] + budget) - 1
            end = boundary(plain, start, end, runs)
            while (
                end > start
                and end < len(plain)
                and (
                    unicodedata.combining(plain[end])
                    or plain[end] in "\ufe0f\u200d"
                    or plain[end - 1] == "\u200d"
                    or 0x1F3FB <= ord(plain[end]) <= 0x1F3FF
                )
            ):
                end -= 1
            if end <= start:
                end = bisect_right(positions, positions[start] + budget) - 1
            cut, stop = fold_region(plain, runs, start, end, fold)
            body = formatted(plain, runs, start, stop, cut)
            if stop < end:
                body += formatted(plain, runs, stop, end, end)
            parts.append(heading + body + label)
            start = end
        if len(parts) == count:
            return parts
        count = len(parts)


def render(text, prefix):
    yield from pages(text, prefix, legacy=True)
