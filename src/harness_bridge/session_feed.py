"""Reconcile session history after idle, transport loss and dropped SSE hints."""

from harness_bridge.i18n import fragment

import queue
import time
from pathlib import Path
from harness_bridge.clients import Offline, oc
from harness_bridge.catalog import project, visible
from harness_bridge.store import Store
from harness_bridge.event_stream import Stream
from harness_bridge import channels


def text_of(row):
    return "\n".join(x["text"] for x in row.get("content", []) if x["type"] == "text").strip()


def newer(api, path, anchor):
    """Stop at a stable ID. A missing boundary must not dump a private old chat."""
    rows = {}
    cursors = set()
    cursor = None
    while True:
        page = api(
            path + "message",
            limit=16 if not cursor else 100,
            **({"cursor": cursor} if cursor else {"order": "desc"}),
        )
        for row in page["data"]:
            if row["id"] == anchor:
                return list(reversed(rows.values()))
            rows.setdefault(row["id"], row)
        cursor = (page.get("cursor") or {}).get("next")
        if not cursor:
            if anchor == "empty":
                return list(reversed(rows.values()))
            raise Offline("Граница истории недоступна")
        if cursor in cursors:
            raise Offline("Курсор повторился")
        cursors.add(cursor)


def can_read(s, ses):
    sid = ses["sid"]
    state = channels.get(s, sid)
    return (
        state.get("on")
        and state.get("owner") == s.get("owner")
        and not s.get("pause")
        and visible(s, sid, ses["path"])
        and not s.one(
            "select 1 from jobs where sid=? and state in ('running','stopping','ready','preparing','unknown')",
            sid,
        )
    )


def fetch(ses, state, api=oc):
    sid = ses["sid"]
    path = "session/" + sid + "/"
    info = api(path[:-1])["data"]
    if (
        info["id"] != sid
        or info.get("parentID")
        or info["time"].get("archived")
        or project(info["location"]["directory"]) != Path(ses["path"])
    ):
        raise Offline("Сессия или проект изменились")
    rows = newer(api, path, state["anchor"])
    questions = []
    for kind in ("permission", "form"):
        for req in api(path + kind)["data"]:
            if req.get("sessionID", sid) == sid:
                questions.append(dict(method=kind, id=req["id"], params=req))
    return rows, questions


def process(app, ses, expected, rows, questions=(), quiet=False):
    s = app.s
    sid = ses["sid"]
    state = channels.get(s, sid)
    if state != expected or not can_read(s, ses):
        return
    owned = state.get("source") == "telegram"
    for row in rows:
        kind, mid = row["type"], row["id"]
        if kind == "user":
            if s.get("bg_close:" + sid) is not None:
                s.put("bg_close:" + sid, None)
            state["continuation"] = False
            origin = channels.classify(s, sid, row)
            if origin == "unknown":
                from harness_bridge.store import uid

                if not state.get("compact"):
                    state["choice"] = uid()
                state.update(compact=True, job=None, source=origin)
            owned = False
        elif kind == "synthetic":
            meta = row.get("metadata") or {}
            token = meta.get("shellID")
            parent = (
                s.get("shell:" + sid + ":" + str(token))
                if token and meta.get("source") == "shell"
                else None
            )
            owned = bool(
                parent
                and parent == state.get("job")
                and not state.get("compact")
                and meta.get("jobID") == token
                and meta.get("state") in ("completed", "failed")
            )
            state["continuation"] = owned
            if token and owned:
                s.put("shell:" + sid + ":" + token, None)
            state["source"] = "telegram" if owned else "internal"
        elif kind == "idle":
            owned = False
            state["source"] = "idle"
            state["continuation"] = False
            if row.get("outcome") not in ("succeeded", "interrupted") and not state.get("reported"):
                channels.publish(
                    app, sid, mid, "OpenCode · ошибка выполнения", success=False, quiet=quiet
                )
            state["reported"] = False
        elif kind == "assistant":
            finish = row.get("finish")
            if not finish or not row.get("time", {}).get("completed"):
                if owned:
                    state["assistant"] = mid
                break
            if owned:
                state["assistant"] = mid
                for part in row.get("content", []):
                    token = (part.get("state", {}).get("metadata") or {}).get("shellID")
                    if part["type"] == "tool" and token:
                        s.put("shell:" + sid + ":" + token, state.get("job"))
            text = text_of(row)
            if finish == "stop" and text:
                channels.publish(
                    app, sid, mid, text, quiet=quiet, source_at=row["time"]["completed"] / 1000
                )
                state["reported"] = True
            elif finish in ("length", "content-filter", "unknown") and text:
                channels.publish(
                    app,
                    sid,
                    mid,
                    fragment(app.s, "Неполный ответ · ") + finish + "\n" + text,
                    success=False,
                    quiet=quiet,
                )
                state["reported"] = True
        state["anchor"] = mid
        s.put("channel:" + sid, state)
    state["last_active"] = bool(questions)
    if rows:
        state["busy"] = rows[-1]["type"] != "idle"
    s.put("channel:" + sid, state)
    if (
        rows
        and rows[-1]["type"] == "idle"
        and s.get("bg_close:" + sid) is not None
        and s.get("bg_close:" + sid) == state.get("version")
    ):
        s.put("bg_close:" + sid, None)
        route = {"ui": "stop:" + sid, "sid": sid}
        if rows[-1].get("outcome") == "interrupted":
            app.close_chat(sid)
            app.say("Работа завершена. Канал отключён.", route=route)
            return
        app.say("Остановка не подтверждена. История сохранена.", route=route)
    if hasattr(app, "sync_external"):
        app.sync_external(ses, state, questions, owned, rows)


def subscriptions(s, h):
    return list(
        s.sql(
            """select sessions.* from sessions join kv on k='channel:'||sid
        where h=? and json_extract(v,'$.on')=1 and json_extract(v,'$.owner')=?""",
            h,
            s.get("owner"),
        )
    )


def run_oc(stop):
    from harness_bridge.stats import App

    s = Store()
    app = App(s, s.get("owner"))
    reader = Stream().start()
    deadline = 0
    known = {}
    pending = set()
    last = {}
    try:
        while not stop.is_set():
            try:
                sid, kind, _ = reader.hints.get(timeout=0.25)
                if kind == "server.connected":
                    deadline = 0
                elif sid in known:
                    pending.add(sid)
                elif sid and channels.get(s, sid).get("on"):
                    deadline = 0
            except queue.Empty:
                pass
            now = time.monotonic()
            if now >= deadline:
                known = {r["sid"]: r for r in subscriptions(s, "opencode")}
                pending.update(known)
                s.put("stream_status", dict(connected=reader.connected, at=s.now()))
                deadline = now + 5
            if s.get("pause"):
                continue
            for sid in list(pending):
                if stop.is_set():
                    break
                if last.get(sid, 0) + 0.25 > now:
                    continue
                pending.discard(sid)
                ses = known.get(sid)
                if not ses or not can_read(s, ses):
                    continue
                state = channels.get(s, sid)
                if not state.get("anchor"):
                    continue
                try:
                    from harness_bridge.drivers import external

                    rows, questions = fetch(dict(ses, sid=external(s, sid)), state)
                    if stop.is_set():
                        break
                    s.atomic(process, app, ses, state, rows, questions)
                    if s.get("feed_error:" + sid):
                        s.put("feed_error:" + sid, None)
                        s.event("feed_restored", sid)
                except Exception as exc:
                    if not s.get("feed_error:" + sid):
                        s.event("feed_error", sid, error=type(exc).__name__)
                        s.put("feed_error:" + sid, True)
                last[sid] = time.monotonic()
    finally:
        reader.close()
        s.db.close()


def retire_question(app, j):
    from harness_bridge.cleanup import retire_card

    s = app.s
    for (q,) in list(s.sql("select id from questions where job=? and state!='confirmed'", j)):
        s.sql("update questions set state='closed' where id=?", q)
        s.sql(
            "update outbox set state='cancelled' where state='ready' and json_extract(route,'$.question')=?",
            q,
        )
        retire_card(s, app.owner, q)
    s.sql("update jobs set state='done' where id=? and state='external'", j)


def reconcile_requests(app, ses, state, requests, owned):
    from harness_bridge.store import uid

    sid = ses["sid"]
    s = app.s
    gate = dict(
        sid=sid, owner=app.owner, channel_epoch=state["version"], grant=s.get("epoch:" + sid, 0)
    )
    waiting = {req["id"]: req for req in requests}
    for job in list(s.sql("select * from jobs where sid=? and state='external'", sid)):
        req = waiting.get(job["turn"])
        if req and s.get("external:" + job["id"]) == gate and s.get("request:" + job["id"]) == req:
            waiting.pop(req["id"])
        else:
            retire_question(app, job["id"])
    current = app.session(sid)
    for rid, req in waiting.items():
        key = "answered:" + sid + ":" + rid
        if s.get(key):
            continue
        params = req["params"]
        source = (params.get("source") or {}).get("messageID")
        trusted = (
            owned
            and state.get("continuation")
            and source
            and source == state.get("assistant")
            and state.get("grant") == gate["grant"]
            and not state.get("compact")
            and req["method"] == "permission"
        )
        if trusted and not s.get("uncertain:" + key) and allowed(current, params, s.now()):
            # A matching background shell and unchanged request are both required.
            path = "session/" + sid
            info = oc(path)["data"]
            if info["id"] != sid or project(info["location"]["directory"]) != Path(current["path"]):
                continue
            if params not in oc(path + "/permission")["data"]:
                continue
            if allowed(current, params, s.now()):
                try:
                    oc(path + "/permission/" + rid + "/reply", dict(decision="once"))
                except Exception:
                    s.put("uncertain:" + key, True)
                    continue
                s.put(key, True)
                s.event("auto_permission", sid, mode=current["mode"], background=True)
                continue
        j = uid()
        s.sql(
            "insert into jobs values(?,?,null,?,?,'external',?,?,?,?)",
            j,
            s.now(),
            sid,
            ses["h"],
            "{}",
            rid,
            s.now(),
            req["method"],
        )
        s.put("external:" + j, gate)
        s.put("request:" + j, req)
        app.ask(j, req)


def allowed(ses, params, now):
    if ses["until"] and ses["until"] <= now:
        return False
    if ses["mode"] == "full":
        return True
    paths = params.get("resources")
    return (
        ses["mode"] == "auto"
        and params.get("action") in ("read", "edit", "write")
        and paths
        and all(
            Path(x).is_absolute() and Path(x).resolve().is_relative_to(Path(ses["path"]))
            for x in paths
        )
    )
