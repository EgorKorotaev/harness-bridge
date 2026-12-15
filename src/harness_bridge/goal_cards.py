"""Project confirmed client goals onto bot-owned Telegram messages."""

from hashlib import sha256

from harness_bridge.catalog import safe, visible
from harness_bridge.dialog_state import badge
from harness_bridge.store import uid


def key(sid):
    return "goal_pin:" + sid


def retire(s, sid):
    state = s.get(key(sid))
    if not state:
        return
    s.put(key(sid), None)
    owner = state["owner"]
    mid = state.get("mid")
    s.sql(
        """update outbox set state='cancelled' where state='ready' and
          json_extract(route,'$.pin')=?""",
        state["token"],
    )
    if mid and owner == s.get("owner"):
        route = dict(owner=owner, sid=sid, retiring_pin=state["token"])
        s.send("unpinChatMessage", route, message_id=mid)
        s.send("deleteMessage", route, message_id=mid)


def sync(s, sid, goal):
    session = s.one("select * from sessions where sid=?", sid)
    if not session or session["h"] != "codex":
        return
    active = bool(goal and goal.get("status") == "active")
    s.put("active_goal:" + sid, active)
    owner = s.get("owner")
    channel = s.get("channel:" + sid, {})
    if (
        not active
        or not owner
        or channel.get("owner") != owner
        or not channel.get("on")
        or not visible(s, sid, session["path"])
    ):
        return retire(s, sid)
    objective = safe(goal.get("objective", "")).strip()
    if not objective:
        return
    text = (
        "🎯 "
        + badge(s, sid, True)
        + " Codex · "
        + safe(session["title"])[:96]
        + "\n"
        + objective[:1750]
    )
    digest = sha256(text.encode()).hexdigest()
    state = s.get(key(sid))
    if state and state["owner"] != owner:
        retire(s, sid)
        state = None
    if state and digest == state["digest"]:
        if state.pop("pending", None) is not None:
            s.put(key(sid), state)
        if (
            state.get("mid")
            and s.get("pin_error:" + sid) == "pinChatMessage"
            and state.get("retry_at", 0) <= s.now()
        ):
            state["retry_at"] = s.now() + 300
            s.put(key(sid), state)
            s.send(
                "pinChatMessage",
                dict(owner=owner, sid=sid, pin=state["token"], initiative=True),
                message_id=state["mid"],
                disable_notification=True,
            )
        return
    if state and not state.get("mid"):
        # The previous send may already be on the wire. Edit it after confirmation.
        state["pending"] = text
        s.put(key(sid), state)
        return
    state = state or dict(owner=owner, token=uid())
    state["digest"] = digest
    s.put(key(sid), state)
    route = dict(owner=owner, sid=sid, pin=state["token"], initiative=True)
    if state.get("mid"):
        s.send("editMessageText", route, message_id=state["mid"], text=text)
    else:
        s.send("sendMessage", route, text=text, disable_notification=True)


def valid(s, route):
    if not route.get("pin"):
        return True
    state = s.get(key(route["sid"]))
    return state and state["token"] == route["pin"] and state["owner"] == route["owner"]


def receipt(s, method, route, result):
    sid = route["sid"]
    if method == "sendMessage":
        mid = result["message_id"]
        if not valid(s, route):
            if route["owner"] == s.get("owner"):
                s.send("deleteMessage", dict(owner=route["owner"], sid=sid), message_id=mid)
            return
        state = s.get(key(sid))
        if state.get("mid"):
            return
        state["mid"] = mid
        if text := state.pop("pending", None):
            state["digest"] = sha256(text.encode()).hexdigest()
            s.send("editMessageText", route, message_id=mid, text=text)
        s.put(key(sid), state)
        s.send("pinChatMessage", route, message_id=mid, disable_notification=True)
    elif method == "pinChatMessage" and valid(s, route):
        s.put("pin_error:" + sid, None)
