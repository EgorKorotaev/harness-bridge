from clients import Codex, oc
from store import Store
from catalog import discover, register, visible, safe, forbidden


def codex_turns(c, sid):
    cursor = None
    while True:
        page = c.call(
            "thread/turns/list", threadId=sid, limit=20, cursor=cursor, itemsView="summary"
        )
        for turn in page["data"]:
            if not turn.get("startedAt"):
                continue
            at = turn["startedAt"]
            for x in turn["items"]:
                kind = x["type"]
                if kind == "userMessage":
                    yield (
                        x["id"],
                        at,
                        "user",
                        "\n".join(p["text"] for p in x["content"] if p["type"] == "text"),
                        {},
                    )
                if kind == "agentMessage" and x.get("phase") != "commentary":
                    yield x["id"], turn.get("completedAt") or at, "assistant", x["text"], {}
            if turn.get("completedAt"):
                metrics = dict(status=turn["status"])
                if turn.get("durationMs") is not None:
                    metrics["duration"] = turn["durationMs"] / 1000
                yield turn["id"], at, "end", "", metrics
        cursor = page.get("nextCursor")
        if not cursor:
            return


def oc_messages(sid):
    cursor = None
    while True:
        page = oc(
            "session/" + sid + "/message",
            limit=50,
            **({"cursor": cursor} if cursor else {"order": "desc"}),
        )
        for x in page["data"]:
            k = x["type"]
            at = x["time"]["created"] / 1000
            if k == "assistant":
                m = dict(tokens=x.get("tokens"))
                t = x["time"]
                if t.get("firstToken"):
                    m["ttft"] = (t["firstToken"] - t["created"]) / 1000
                if t.get("completed"):
                    m["duration"] = (t["completed"] - t["created"]) / 1000
                for p in x["content"]:
                    if p["type"] == "tool":
                        yield (
                            p["id"],
                            at,
                            "tool",
                            "",
                            dict(
                                name=p["name"], failed=p.get("state", {}).get("status") == "error"
                            ),
                        )
                yield (
                    x["id"],
                    at,
                    k,
                    "\n".join(p["text"] for p in x["content"] if p["type"] == "text"),
                    m,
                )
            if k == "user":
                yield x["id"], at, k, x["text"], {}
            if k == "compaction":
                yield x["id"], at, k, "", {}
        cursor = (page.get("cursor") or {}).get("next")
        if not cursor:
            return


def index(s, row, records):
    sid, h, path, model, title, stamp = row
    if not visible(s, sid, path):
        return
    register(s, row)
    for ident, at, kind, text, metrics in records:
        if forbidden(text):
            continue
        key = h + ":" + sid + ":" + ident
        if text:
            s.sql(
                "insert or replace into history values(?,?,?,?,?)", key, sid, at, kind, safe(text)
            )
        job = s.one(
            "select id from jobs where sid=? and (turn=? or (at-2<=? and updated+2>=? and turn is not null))",
            sid,
            ident,
            at,
            at,
        )
        if not job:
            s.event(kind, sid, source="local", key=key, at=at, model=model, **metrics)
    s.put("indexed:" + sid, stamp)


def sync(s, h):
    rows = list(discover(h))
    c = Codex() if h == "codex" else None
    count = 0
    try:
        for row in rows:
            sid, _, path, _, _, stamp = row
            if s.get("indexed:" + sid) == stamp or not visible(s, sid, path):
                continue
            if s.one("select id from jobs where sid=? and state in ('running','stopping')", sid):
                continue
            try:
                records = list(codex_turns(c, sid) if c else oc_messages(sid))
                s.atomic(index, s, row, records)
                count += 1
            except Exception as e:
                s.event("index_error", sid, source="bridge", error=type(e).__name__)
    finally:
        if c:
            c.close()
    return count


if __name__ == "__main__":
    s = Store()
    for h in ("codex", "opencode"):
        print(h, sync(s, h), s.one("select count(*) from history")[0], flush=True)
    print(
        [
            tuple(x)
            for x in s.sql(
                "select metrics,count(*) from events where kind='index_error' group by metrics"
            )
        ]
    )
