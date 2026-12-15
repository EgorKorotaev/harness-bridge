"""Use client-submitted identifiers only when proving that a request arrived."""

from contextlib import closing
from harness_bridge.catalog import visible
from harness_bridge.drivers import external, verify
from harness_bridge.clients import Codex, oc
from harness_bridge.store import Store


def codex_receipt(client, sid, key):
    # A queue entry may be consumed between checking the queue and reading turns.
    try:
        for item in client.call("thread/queue/list", threadId=sid)["data"]:
            if item.get("clientUserMessageId") == key:
                return item["id"], "accepted"
    except Exception:
        pass
    cursor = None
    seen = set()
    while True:
        page = client.call(
            "thread/turns/list", threadId=sid, itemsView="summary", limit=30, cursor=cursor
        )
        for turn in page["data"]:
            if any(
                m.get("type") == "userMessage" and m.get("clientId") == key for m in turn["items"]
            ):
                return turn["id"], turn["status"]
        cursor = page.get("nextCursor")
        if not cursor or cursor in seen:
            return None
        seen.add(cursor)


def oc_receipt(sid, key):
    from harness_bridge.drivers import pages

    def fetch(cursor):
        page = oc(
            "session/" + sid + "/message",
            limit=30,
            **({"cursor": cursor} if cursor else {"order": "desc"}),
        )
        return page["data"], (page.get("cursor") or {}).get("next")

    outcome = None
    for row in pages(fetch):
        if row["type"] == "idle":
            outcome = row.get("outcome")
        if row["type"] == "user":
            if row["id"] == key:
                return key, outcome or "accepted"
            outcome = None
        elif (
            row["type"] == "assistant"
            and row.get("finish") == "stop"
            and row.get("time", {}).get("completed")
            and not outcome
        ):
            outcome = "completed"


def check(s, job):
    record = s.one("select * from sessions where sid=?", job["sid"])
    if not record or record["h"] != job["h"] or not visible(s, job["sid"], record["path"]):
        return
    sid = external(s, job["sid"])
    key = s.get("submission:" + job["id"]) or job["turn"]
    if not key:
        return
    if job["h"] == "codex":
        with closing(Codex()) as c:
            info = c.call("thread/read", threadId=sid, includeTurns=False)["thread"]
            verify(info, sid, info["cwd"], record["path"])
            found = codex_receipt(c, sid, key)
    elif job["h"] == "opencode":
        info = oc("session/" + sid)["data"]
        verify(info, sid, info["location"]["directory"], record["path"])
        found = oc_receipt(sid, key)
    else:
        return
    if not found:
        return
    turn, status = found
    if not visible(s, job["sid"], record["path"]):
        return
    state = {
        "completed": "done",
        "succeeded": "done",
        "failed": "failed",
        "interrupted": "stopped",
    }.get(status)
    if status in ("accepted", "inProgress", "running"):
        s.put("input:" + job["sid"] + ":" + turn, job["id"])
        s.sql("update jobs set stage=? where id=? and state='unknown'", status, job["id"])
    if state:

        def finish():
            if s.sql(
                "update jobs set state=?,turn=?,stage=? where id=? and state='unknown'",
                state,
                turn,
                status,
                job["id"],
            ).rowcount:
                s.put("input:" + job["sid"] + ":" + turn, job["id"])
                s.sql("update transfers set status='confirmed' where job=?", job["id"])
                from harness_bridge import request_pins

                request_pins.settle(s, job["id"])
                s.event("reconciled", job["sid"], job=job["id"], status=status)

        if s.db.in_transaction:
            finish()
        else:
            s.atomic(finish)
    return status


def pending(stop):
    s = Store()
    try:
        while not stop.is_set():
            active = False
            if not s.get("pause"):
                for job in list(
                    s.sql("""select j.* from jobs j where state='unknown'
                           and (h='codex' or exists(select 1 from transfers where job=j.id))""")
                ):
                    if stop.is_set():
                        return
                    try:
                        status = check(s, job)
                        active = active or status in ("accepted", "inProgress", "running")
                    except Exception as exc:
                        s.event("reconciliation_unavailable", job["sid"], error=type(exc).__name__)
            stop.wait(5 if active else 60)
    finally:
        s.db.close()
