"""Telegram presentation and activity, independent of the harness clock."""

import itertools
from hashlib import sha256
from pathlib import Path

from harness_bridge.catalog import safe, visible

SYMBOLS = (
    "🦊🐳🐼🦉🐝🐯🐧🐙🐬🐸🦁🦆🦋🐢🐘🦔🐱🐶🐺🦄🐴🦀🐠🐞🐍🦖🦅🐨🐿🐭🦜🦝",
    "🌿🎸🍄🔥🌻🍎🎈🔔🧩🎨🌵🚲🌴🍒🍇🧸🎩🥕🚀🌷🥁🍉⚓🍁🌲🍕🎻🪁🎲🚗🍓🏀",
    "🌙🍋💎⚡🌈⭐🔴🟠🟡🟢🔵🟣💚❄🌊☀🌍🌸🏆🧡💜💫🔑🎯🎁🔶🔷🪐🎵🍀🍂🎀",
)


def bootstrap(s):
    if s.get("ui_initialized"):
        return
    for row in s.sql("""select sid,max(at) stamp from jobs where sid is not null and mid is not null
                   and state not in ('held','cancelled') group by sid order by stamp"""):
        sid = row["sid"]
        if not s.get("touch:" + sid):
            s.put("touch:" + sid, row["stamp"])
        badge(s, sid, True)
    s.put("ui_initialized", True)


def badge(s, sid, create=False):
    key = "badge:" + sid
    existing = s.get(key)
    if existing or not create:
        return existing or "🖥"
    used = {v for (v,) in s.sql("select json_extract(v,'$') from kv where k like 'badge:%'") if v}
    recent = [
        s.get("badge:" + row[0])
        for row in s.sql(
            """select substr(k,7) from kv where k like 'touch:%' order by cast(v as real) desc limit 16"""
        )
    ]
    seed = sha256(sid.encode()).digest()
    choices = [
        letters[b % len(letters) :] + letters[: b % len(letters)]
        for letters, b in zip(SYMBOLS, seed)
    ]
    for distinct in (True, False):
        options = [
            "".join(ch for ch in group if not distinct or not any(a and ch in a for a in recent))
            for group in choices
        ]
        for triple in itertools.product(*options):
            result = "".join(triple)
            if result not in used:
                s.put(key, result)
                return result
    return "💬"


def touch(s, sid, work=True):
    s.put("touch:" + sid, s.now())
    s.put("ended:" + sid, False)
    if work:
        s.put("await_delivery:" + sid, True)
    else:
        s.put("seen:" + sid, s.now())
    return badge(s, sid, True)


def delivered(s, route):
    sid = route.get("sid")
    if route.get("result") and route.get("job") and not route.get("snapshot"):
        from harness_bridge import request_pins

        request_pins.settle(s, route["job"])
    if not sid or not route.get("result") or route.get("snapshot") or route.get("artifact"):
        return
    if route.get("page_index", 0) + 1 < route.get("total", 1):
        return
    if route.get("series") and s.one(
        """select 1 from outbox where json_extract(route,'$.series')=?
                and state in ('ready','sending','held','unknown')""",
        route["series"],
    ):
        return
    s.put("await_delivery:" + sid, False)
    s.put("seen:" + sid, s.now())


def recent(s):
    # Old sessions have no touch key. A Telegram job is evidence, an index refresh isn't.
    for row in s.sql("""select r.*, coalesce(json_extract(t.v,'$'), j.stamp) as touched
        from sessions r left join kv t on t.k='touch:'||r.sid
        left join (select sid,max(at) stamp from jobs where mid is not null
        and state not in ('held','cancelled') group by sid) j using(sid)
        order by touched desc,r.last desc,r.sid"""):
        if not s.get("qa:" + row["sid"]) and visible(s, row["sid"], row["path"]):
            yield row


def activity(s, sid):
    if s.one("select 1 from questions where sid=? and state='waiting'", sid):
        return "🟠 Ждёт ответа"
    if s.one(
        "select 1 from jobs where sid=? and state in ('ready','running','preparing','stopping')",
        sid,
    ):
        return "🟢 Работает"
    if s.get("ended:" + sid):
        return ""
    channel = s.get("channel:" + sid, {})
    if channel.get("on") and (channel.get("busy") or s.get("active_goal:" + sid)):
        return "🟢 Работает"
    if s.one("select 1 from jobs where sid=? and state='queued'", sid):
        return "⏸ Очередь" if s.get("paused_queue:" + sid) else "🕓 Очередь"
    if s.get("await_delivery:" + sid):
        return "📨 Ждём доставку"
    if s.now() - s.get("seen:" + sid, 0) < 900:
        return "⚪ Ожидает сообщения"
    return ""


def label(s, row):
    sid = row["sid"]
    goal = " 🎯" if s.get("active_goal:" + sid) else ""
    from harness_bridge import drivers

    name = drivers.title(row["h"])
    path = Path(row["path"])
    same_name = any(
        Path(p[0]).name == path.name and Path(p[0]) != path
        for p in s.sql("select distinct path from sessions where h=?", row["h"])
    )
    project = str(path) if same_name else path.name
    return safe(f"{badge(s, sid)} {name} · {project}{goal}")
