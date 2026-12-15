"""Telegram input pins. Never delete an input or unpin the chat's latest message."""

import json

from harness_bridge.catalog import visible


def key(job):
    return "request_pin:" + job


def active(s):
    return [
        (row["k"].split(":", 1)[1], json.loads(row["v"]))
        for row in s.sql("select k,v from kv where k glob 'request_pin:*'")
    ]


def start(s, job, owner):
    j, sid, mid = job["id"], job["sid"], job["mid"]
    if not mid or job["state"] != "running" or not owner or owner != s.get("owner") or s.get("pause"):
        return
    body = json.loads(job["body"])
    if body.get("goal") or body.get("note") or s.get(key(j)):
        return
    channel = s.get("channel:" + sid, {})
    if not channel.get("on") or channel.get("owner") != owner or channel.get("job") != j:
        return
    session = s.one("select path from sessions where sid=?", sid)
    if not session or not visible(s, sid, session["path"]):
        return
    if s.get(f"manual_pin:{owner}:{mid}"):
        return
    pin = s.send(
        "pinChatMessage",
        dict(owner=owner, sid=sid, request_pin=j, initiative=True),
        message_id=mid,
        disable_notification=True,
    )
    if pin:
        s.put(key(j), dict(owner=owner, sid=sid, mid=mid, pin=pin))


def manual(s, owner, mid):
    """A pin action from the owner takes precedence over automatic cleanup."""
    s.put(f"manual_pin:{owner}:{mid}", True)
    for j, state in active(s):
        if state["mid"] == mid and state["owner"] == owner:
            s.sql("delete from kv where k=?", key(j))


def valid(s, row, route, body):
    if j := route.get("request_pin"):
        state = s.get(key(j))
        return bool(state and state["pin"] == row["id"] and state["mid"] == body["message_id"])
    if pin := route.get("request_unpin"):
        # A previous send can still be in flight when the job ends. The single
        # sender processes this targeted removal only after it has settled.
        if s.get(f"manual_pin:{route['owner']}:{body['message_id']}"):
            return False
        return s.one("select 1 from outbox where id=? and state in ('sent','unknown')", pin)
    return True


def retire(s, j):
    state = s.get(key(j))
    if not state or getattr(s, "silent", False):
        # During queue handoff Telegram is offline. Let recovery schedule the unpin.
        return
    s.sql("delete from kv where k=?", key(j))
    pin = state["pin"]
    s.sql("update outbox set state='cancelled' where id=? and state='ready'", pin)
    if state["owner"] != s.get("owner") or not s.one(
        "select 1 from outbox where id=? and state in ('sending','sent','unknown')", pin
    ):
        return
    s.send(
        "unpinChatMessage",
        dict(owner=state["owner"], sid=state["sid"], request_unpin=pin, retire=True),
        message_id=state["mid"],
    )


def disconnect(s, sid):
    for j, state in active(s):
        if state["sid"] == sid:
            retire(s, j)


def settle(s, j):
    """Both the terminal event and the final receipt can arrive first."""
    state = s.get(key(j))
    if not state:
        return
    job = s.one("select state from jobs where id=?", j)
    if job and job["state"] in ("running", "stopping", "resuming", "unknown"):
        return
    if job and job["state"] in ("done", "failed", "interrupted") and s.one(
        """select 1 from outbox where id>? and method in ('sendMessage','sendVoice')
           and state in ('ready','sending','held','unknown','failed')
           and json_extract(route,'$.job')=? and json_extract(route,'$.result')=1
           and not coalesce(json_extract(route,'$.snapshot'),0)""",
        state["pin"], j,
    ):
        return
    retire(s, j)


def recover(s):
    for j, state in active(s):
        channel = s.get("channel:" + state["sid"], {})
        if (
            state["owner"] != s.get("owner")
            or state["owner"] != channel.get("owner")
            or not channel.get("on")
        ):
            retire(s, j)
        else:
            settle(s, j)
