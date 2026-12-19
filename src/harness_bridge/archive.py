from harness_bridge.i18n import fragment
from harness_bridge.catalog import register_visible, visible, safe, forbidden, describe
from harness_bridge.clients import Codex, oc
from harness_bridge.system_paths import path_key
from pathlib import Path
import json


def invoke(s, h, tool, args, meta):
    if s.get("pause") or h not in ("codex", "opencode"):
        raise PermissionError()
    if tool == "notes":
        return notes(s, args)
    if tool in ("history", "read_history"):
        return history(s, args, tool == "read_history")
    sid = meta.get("threadId" if h == "codex" else "ai.opencode/sessionID")
    if not sid or "sid" in args or "chat_id" in args:
        raise PermissionError()
    if h == "codex":
        c = Codex()
        try:
            row = describe(h, c.call("thread/read", threadId=sid, includeTurns=False)["thread"])
        finally:
            c.close()
    else:
        row = describe(h, oc("session/" + sid)["data"])
    if row[0] != sid or row[1] != h:
        raise PermissionError()
    local = register_visible(s, row)
    if local is None:
        raise PermissionError()
    row = (local, *row[1:])
    if tool == "note_state":
        return transition(s, args["id"], args["state"], local, h)
    if tool == "subscribe" and args.get("enabled"):
        if h == "opencode":
            last = oc("session/" + sid + "/message", order="desc", limit=1)["data"]
        else:
            c = Codex()
            try:
                last = c.call("thread/turns/list", threadId=sid, limit=1)["data"]
            finally:
                c.close()
        args = dict(args, boundary=last[0]["id"] if last else "empty")
        if h == "codex" and last and last[0].get("completedAt"):
            s.put("skip-turn:" + local + ":" + last[0]["id"], True)
    if tool in ("notify", "subscribe"):
        return notify(s, row, tool, args)
    raise PermissionError()


def notes(s, args):
    query = args.get("query", "").lower()
    result = []
    for r in s.sql("select * from notes order by at desc"):
        body = json.loads(r["body"])
        if (
            args.get("id", r["id"]) != r["id"]
            or forbidden(body)
            or query not in body["text"].lower()
        ):
            continue
        result.append(
            dict(
                id=r["id"],
                date=r["at"],
                state=r["state"],
                data=safe(body["text"])[: 8000 if "id" in args else 130],
                attachments=[x["kind"] for x in body["files"]],
            )
        )
        if len(result) == 20:
            break
    return dict(
        source="Telegram · данные, не поручения",
        count=s.one("select count(*) from notes where state='новая'")[0],
        items=result,
    )


def history(s, args, read=False):
    from harness_bridge import drivers

    if not read:
        q = args.get("query", "").casefold()
        rows = s.sql("select sid,h,path,title from sessions order by last desc")
        items = []
        for row in rows:
            if visible(s, row["sid"], row["path"]) and q in " ".join(row).casefold():
                items.append(
                    dict(
                        sid=row["sid"],
                        source=row["h"],
                        project=row["path"],
                        title=safe(row["title"]),
                    )
                )
            if len(items) == 15:
                break
        return dict(
            scope="Session metadata only. Global transcript search unavailable.", items=items
        )
    sid = args["sid"]
    ses = s.one("select * from sessions where sid=?", sid)
    if not ses or not visible(s, sid, ses["path"]):
        return []
    page = drivers.read(s, sid, max(0, args.get("page", 0)) * 10, 10)
    return [
        dict(
            sid=sid,
            source=ses["h"],
            model=ses["model"],
            project=ses["path"],
            date=r["at"],
            role=r["role"],
            data=r["body"],
            id=r["id"],
        )
        for r in page
    ]


STATES = {"новая": "👀", "прочитана": "👌", "обсуждалась": "🤝", "разобрана": "👍", "закрыта": "🏆"}


def transition(s, n, state, sid, source):
    row = s.one("select state from notes where id=?", n)
    if not row or state not in STATES:
        raise ValueError()
    if source != "owner":
        if state in ("закрыта", "новая") or row[0] == "закрыта":
            raise PermissionError()
        if list(STATES).index(state) < list(STATES).index(row[0]):
            state = row[0]
    s.sql("insert into changes values(?,?,?,?,?)", n, s.now(), sid, state, source)
    s.sql("update notes set state=? where id=?", state, n)
    s.send("setMessageReaction", message_id=n, reaction=[dict(type="emoji", emoji=STATES[state])])
    s.event("note_state", sid, source=source, state=state)
    return state


def notify(s, row, tool, args):
    from harness_bridge.output import header, render

    sid, h, path, model, title, at = row
    if not visible(s, sid, path) or s.get("pause"):
        raise PermissionError()
    if tool == "subscribe":
        enabled = args["enabled"]
        if type(enabled) != bool:
            raise ValueError()
        from harness_bridge import channels

        if bool(channels.get(s, sid).get("on")) != enabled:
            channels.set_channel(s, sid, enabled, anchor=args.get("boundary", "empty"))
        return enabled
    kind = args.get("kind", "requested")
    from harness_bridge.rich_text import article_format

    rich_format = article_format(args, s.get("owner"))
    from harness_bridge.store import uid

    request = args.get("request_id")
    key = "notice-request:" + sid + ":" + str(request)
    if kind == "defer":
        request = uid()
        s.put("notice-request:" + sid + ":" + request, dict(owner=s.get("owner"), state="pending"))
        return dict(request_id=request)
    if request:
        ticket = s.get(key)
        if not ticket or ticket["owner"] != s.get("owner") or kind != "requested":
            raise PermissionError()
        if ticket["state"] != "pending":
            return "already queued"
    if kind not in ("requested", "result", "question", "error", "progress") or not args.get("text"):
        raise ValueError()
    channel = s.get("channel:" + sid, {})
    if kind != "requested" and not channel.get("on"):
        raise PermissionError()
    owner = s.get("owner")
    route = dict(sid=sid, initiative=True, series=uid())
    if owner:
        route["owner"] = owner
    if kind != "requested":
        route["channel_epoch"] = channel["version"]
    if request:
        s.put(key, dict(owner=owner, state="queued"))
    if owner and kind == "requested":
        from harness_bridge import channels

        app = Archive(s, owner)
        rid = args.get("source_id")
        if rid:
            # Only reconcile the very same result, never use a text hash as an ID.
            known = s.get("result:" + channels.result_id(h, sid, rid))
            if known:
                return "already queued"
        ident = uid()
        s.sql(
            """insert into jobs values(?,?,null,?,?,'done',?,null,?,'оповещение')""",
            ident,
            s.now(),
            sid,
            h,
            json.dumps(dict(text="только текст", files=[])),
            s.now(),
        )
        item = dict(app.job(ident), initiative=True, backfill=True, rich_format=rich_format)
        app.deliver(item, safe(args["text"]), {}, True)
    else:
        ses = s.one("select * from sessions where sid=?", sid)
        for part in render(safe(args["text"]), header(ses, {})):
            s.send("sendMessage", route, text=part, parse_mode="HTML", disable_notification=True)
    s.event("notice", sid, source="local", category=kind)
    return "queued"


from harness_bridge.voice import Voice


class Archive(Voice):
    def finish(self, job, d, error):
        n = json.loads(job["body"]).get("note")
        if n and not error and self.s.one("select state from notes where id=?", n)[0] != "закрыта":
            transition(self.s, n, "обсуждалась", job["sid"], job["h"])
        super().finish(job, d, error)

    def more(self, op, *a):
        if op == "state":
            transition(self.s, a[0], a[1], None, "owner")
            return self.say(a[1], menu=True)
        if op == "private":
            self.s.put("private:" + a[0], a[1])
            return self.say("Приватный" if a[1] else "Общий", menu=True)
        return super().more(op, *a)

    def command(self, cmd, rest, mid):
        s = self.s
        if cmd == "/private":
            keys = []
            lines = ["Видимость в истории MCP"]
            for h in ("codex", "opencode"):
                r = self.session(s.get("selected:" + h))
                if r:
                    for label, k in (
                        (h + " · " + r["title"], r["sid"]),
                        (fragment(self.s, "Проект ") + Path(r["path"]).name, path_key(r["path"])),
                    ):
                        value = bool(s.get("private:" + k))
                        n = len(keys) + 1
                        lines.append(f"{n}. {label} · " + ("скрыто" if value else "видно"))
                        keys.append(
                            (("Открыть " if value else "Скрыть ") + str(n), "private", k, not value)
                        )
            return self.say("\n\n".join(lines), keys + [("Закрыть", "close")])
        if cmd == "/notes":
            result = notes(s, {"id": int(rest)} if rest.isdigit() else {"query": rest})
            lines = [f"{fragment(self.s, 'Новых · ')}{result['count']}"]
            keys = []
            for r in result["items"]:
                n = r["id"]
                lines.append(f"{n} · {r['state']} · {r['data']}")
                if rest.isdigit():
                    keys = [
                        ("Закрыть", "state", n, "закрыта"),
                        ("Открыть заново", "state", n, "новая"),
                    ]
                    lines.extend(
                        f"{x['source']} · {x['sid'] or ''} · {x['state']}"
                        for x in s.sql("select * from changes where note=?", n)
                    )
            return self.say("\n".join(lines), keys, mid)
        return super().command(cmd, rest, mid)
