"""An ephemeral Telegram view belongs to one object and one generation."""

from harness_bridge.store import uid


def remove(s, owner, mid):
    if mid and not s.one("select 1 from notes where id=?", mid):
        if not s.one(
            """select 1 from outbox where method='deleteMessage'
              and state in ('ready','sending','sent','unknown') and json_extract(body,'$.message_id')=?""",
            mid,
        ):
            s.send("deleteMessage", dict(owner=owner), message_id=mid)
        s.sql("delete from buttons where mid=?", mid)


def open_view(s, route, owner):
    key = route["ui"]
    old = s.get("view:" + key, {})
    token = uid()
    route.update(generation=token, owner=owner)
    s.put("view:" + key, dict(token=token, owner=owner, mid=old.get("mid")))
    s.sql(
        """update outbox set state='cancelled' where state='ready' and method='sendMessage'
             and json_extract(route,'$.ui')=?""",
        key,
    )


def receipt(s, route, mid):
    key = "view:" + route["ui"]
    current = s.get(key)
    if not current or current["token"] != route["generation"]:
        remove(s, route["owner"], mid)
        return
    if current.get("mid") != mid:
        remove(s, current["owner"], current.get("mid"))
    current["mid"] = mid
    s.put(key, current)


def close(s, key):
    current = s.get("view:" + key)
    if current:
        remove(s, current["owner"], current.get("mid"))
        s.sql(
            """update outbox set state='cancelled' where state='ready'
             and json_extract(route,'$.ui')=?""",
            key,
        )
        s.put("view:" + key, {})


def end(s, j):
    for topic in ("progress", "stall", "repeat", "connection", "steer"):
        close(s, topic + ":" + j)
