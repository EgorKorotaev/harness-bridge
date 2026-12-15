"""One destination per session. Called inside the bridge's Store.atomic."""

from harness_bridge.catalog import visible, safe
from harness_bridge.store import uid
import json


def get(s, sid):
    return s.get("channel:" + sid, {})


def set_channel(s, sid, on, *, job=None, anchor=None, owner=None, origin="owner"):
    old = get(s, sid)
    clear_choice(s, sid)
    version = old.get("version", 0) + 1
    state = dict(
        on=on,
        version=version,
        owner=owner if owner is not None else s.get("owner"),
        job=job,
        anchor=anchor,
        compact=False,
        source=origin,
        at=s.now(),
    )
    s.put("channel:" + sid, state)
    # Compatibility flag for earlier clients, never used to infer a grant.
    s.put("notify:" + sid, on)
    s.event("channel", sid, enabled=on, origin=origin)
    if not on:
        from harness_bridge.cleanup import retire_card
        from harness_bridge import goal_cards, request_pins

        goal_cards.retire(s, sid)
        request_pins.disconnect(s, sid)

        for row in list(
            s.sql(
                """select q.id,q.job from questions q join jobs j on q.job=j.id
                  where j.sid=? and j.state='external' and q.state='waiting'""",
                sid,
            )
        ):
            s.sql("update questions set state='closed' where id=?", row["id"])
            retire_card(s, state["owner"], row["id"])
            s.sql("update jobs set state='done' where id=?", row["job"])
        s.sql(
            """update outbox set state='cancelled' where state in ('ready','held')
           and json_extract(route,'$.sid')=? and json_extract(route,'$.channel_epoch') is not null""",
            sid,
        )
    return state


def accepted(s, job, turn, owner):
    sid = job["sid"]
    if s.get("archived:" + sid):
        return
    state = get(s, sid)
    if state.get("job") == job["id"] and state.get("anchor") == turn:
        return
    if not state.get("on") or state.get("owner") != owner:
        state = set_channel(
            s, sid, True, job=job["id"], anchor=turn, owner=owner, origin="telegram"
        )
    from harness_bridge.dialog_state import touch

    touch(s, sid)
    clear_choice(s, sid)
    state.update(
        job=job["id"],
        anchor=turn,
        compact=False,
        choice=None,
        continuation=False,
        source="telegram",
        grant=s.get("epoch:" + sid, 0),
        at=s.now(),
    )
    s.put("channel:" + sid, state)
    s.put("input:" + sid + ":" + turn, job["id"])


def classify(s, sid, item):
    if item["type"] != "user":
        return "internal"
    if s.get("input:" + sid + ":" + item["id"]):
        return "telegram"
    # No proof of local authorship in unlabelled OpenCode user messages.
    return "unknown"


def valid(s, route, owner):
    if route.get("owner", owner) != owner:
        return False
    if "channel_epoch" not in route:
        return True
    state = get(s, route["sid"])
    return (
        state.get("on")
        and state.get("owner") == owner
        and state.get("version") == route["channel_epoch"]
    )


def result_id(h, sid, mid):
    return h + ":" + sid + ":" + mid


def publish(
    app,
    sid,
    mid,
    text,
    metrics=None,
    job=None,
    *,
    success=True,
    automatic=True,
    quiet=False,
    snapshot=False,
    source_at=None,
):
    s = app.s
    state = get(s, sid)
    ses = app.session(sid)
    if not ses or not text.strip():
        return
    if automatic and (not state.get("on") or state.get("owner") != app.owner):
        return
    if automatic and (s.get("pause") or not visible(s, sid, ses["path"])):
        return
    rid = result_id(ses["h"], sid, mid)
    if automatic and not snapshot:
        if source_at and source_at < s.get("resume_since", 0):
            return
        if s.one("select 1 from events where id=?", "published:" + rid):
            return
    if s.get("result:" + rid):
        if snapshot:
            from harness_bridge.voice import without_speech

            original = app.job(s.get("parent:" + rid))
            if original:
                app.send_text(
                    dict(
                        original,
                        rid=rid,
                        series=uid(),
                        snapshot=True,
                        channel_epoch=state["version"],
                        initiative=True,
                    ),
                    without_speech(safe(text)),
                    {},
                    False,
                )
        return
    if job is None:
        job = app.job(state.get("job"))
        if job and job["sid"] != sid:
            return
    if not job:
        ident = uid()
        s.sql(
            """insert into jobs values(?,?,null,?,?,'done',?,null,?,'ответ с ПК')""",
            ident,
            s.now(),
            sid,
            ses["h"],
            json.dumps(dict(text="", files=[])),
            s.now(),
        )
        job = app.job(ident)
    item = dict(job, rid=rid, backfill=quiet, snapshot=snapshot)
    if source_at:
        item["source_at"] = source_at
    if automatic:
        item.update(
            channel_epoch=state["version"], compact=state.get("compact", False), initiative=True
        )
    app.deliver(item, safe(text), metrics or {}, success)
    s.event("session_result", sid, key="published:" + rid, job=job["id"])
    return rid


def choice_markup(s, owner, sid, route):
    state = get(s, sid)
    version = state.get("choice")
    group = uid()
    route.update(group=group, choice=version)
    buttons = []
    for label, keep in (("Оставить", True), ("Убрать", False)):
        key = uid()
        s.sql(
            "insert into buttons values(?,?,?,?,?,null)",
            key,
            owner,
            s.now() + 86400,
            group,
            json.dumps(["choice", sid, version, group, keep]),
        )
        buttons.append(dict(text=label, callback_data=key))
    return dict(inline_keyboard=[buttons])


def clear_choice(s, sid, item=None):
    if item is None:
        item = s.get("choice:" + sid)
        s.put("choice:" + sid, None)
    if item:
        s.sql("delete from buttons where groupid=?", item["group"])
        s.send(
            "editMessageReplyMarkup",
            dict(owner=item["owner"], retire=True),
            message_id=item["mid"],
            reply_markup=dict(inline_keyboard=[]),
        )


def choice_receipt(s, route, mid, ordinal):
    sid = route["sid"]
    item = dict(group=route["group"], mid=mid, ordinal=ordinal, owner=route["owner"])
    previous = s.get("choice:" + sid)
    state = get(s, sid)
    if (
        not state.get("compact")
        or state.get("choice") != route["choice"]
        or (previous and previous["ordinal"] >= ordinal)
    ):
        if not previous or previous["mid"] != mid:
            clear_choice(s, sid, item)
        return
    clear_choice(s, sid)
    s.put("choice:" + sid, item)


def choose(app, sid, generation, group, keep):
    s = app.s
    state = get(s, sid)
    current = s.get("choice:" + sid)
    if not (
        current
        and state.get("compact")
        and state.get("choice") == generation
        and current["group"] == group
        and current["mid"] == app.edit
        and state.get("owner") == app.owner
    ):
        app.toast = "Уже есть более свежий выбор"
        return
    if keep:
        state.update(compact=False, choice=None)
        s.put("channel:" + sid, state)
        clear_choice(s, sid)
    else:
        set_channel(s, sid, False, owner=app.owner)
    app.toast = "Доставка продолжится" if keep else "Работа на ПК"
    app.edit = None
