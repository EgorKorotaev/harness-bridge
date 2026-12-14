"""Download links are scoped to one visible project, message and file digest."""

from i18n import fragment

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import unquote

from catalog import safe, visible
from media import outgoing
from store import uid


def resolve(base, link):
    if re.match(r"^(?:https?|file|ftp|data):|^[/\\]{2}", link, re.IGNORECASE):
        raise ValueError("remote")
    path = Path(unquote(link.split("#")[0]))
    if path.drive and not path.is_absolute():
        raise ValueError("drive")
    if any(
        x == ".." or x.startswith(".") or ":" in x for x in path.parts[1 if path.anchor else 0 :]
    ):
        raise ValueError("path")
    return outgoing(base / path, base)


def attach(app, route, body, ses, text):
    if not visible(app.s, ses["sid"], ses["path"]):
        return
    base = Path(ses["path"])
    seen = set()
    for match in re.finditer(r"\[[^\]\n]*\]\(([^)\n]{1,480})\)", text):
        try:
            p = resolve(base, match[1].strip("<>"))
            if not visible(app.s, ses["sid"], str(p.parent)):
                continue
            if p in seen or p.suffix.lower() in (".key", ".pem", ".pfx", ".env", ".sqlite", ".db"):
                continue
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
        except (ValueError, OSError):
            continue
        seen.add(p)
        key = uid()
        group = route.setdefault("group", uid())
        app.s.sql(
            "insert into buttons values(?,?,?,?,?,null)",
            key,
            app.owner,
            app.s.now() + 86400,
            group,
            json.dumps(["download", ses["sid"], str(p.relative_to(base)), digest]),
        )
        size = p.stat().st_size
        label = f"📎 {safe(p.name)[:34]} · {size / 1024:.1f}{fragment(app.s, ' КБ')}"
        body.setdefault("reply_markup", {"inline_keyboard": []})["inline_keyboard"].append(
            [{"text": label, "callback_data": key}]
        )
        if len(seen) >= 8:
            break


def download(app, sid, rel, digest):
    ses = app.session(sid)
    try:
        if not ses or not visible(app.s, sid, ses["path"]):
            raise ValueError
        base = Path(ses["path"])
        p = resolve(base, rel)
        if not visible(app.s, sid, str(p.parent)):
            raise ValueError
        if hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            raise ValueError
    except (OSError, ValueError):
        app.toast = "Файл изменился или недоступен."
        return
    app.s.send(
        "sendDocument",
        {"sid": sid, "owner": app.owner, "series": uid(), "result": True, "initiative": True},
        _path=str(p),
        _base=str(base),
        _digest=digest,
        caption=safe(p.name),
        reply_parameters={"message_id": app.edit, "allow_sending_without_reply": True},
    )
    app.toast = "Файл в очереди"
