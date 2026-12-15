"""Read-only catch-up for Codex threads outside the writing stdio connection."""

from harness_bridge.clients import Codex, Offline
from harness_bridge.store import Store, uid
from harness_bridge.session_feed import can_read, subscriptions
from harness_bridge.catalog import project
from pathlib import Path
from harness_bridge import channels


def recent(c, sid, anchor):
    rows = []
    cursor = None
    seen = set()
    while True:
        page = c.call(
            "thread/turns/list", threadId=sid, limit=20, itemsView="summary", cursor=cursor
        )
        for turn in page["data"]:
            rows.append(turn)
            if turn["id"] == anchor:
                return rows[::-1]
        cursor = page.get("nextCursor")
        if not cursor:
            if anchor == "empty":
                return rows[::-1]
            raise Offline("Не найдена граница ветки Codex")
        if cursor in seen:
            raise Offline("Курсор Codex повторился")
        seen.add(cursor)


def ingest(app, ses, expected, turns):
    s = app.s
    sid = ses["sid"]
    state = channels.get(s, sid)
    if state != expected or not can_read(s, ses):
        return
    for turn in turns:
        tid = turn["id"]
        if turn.get("status") not in ("completed", "failed", "interrupted") or not turn.get(
            "completedAt"
        ):
            break
        if (
            tid != state["anchor"]
            and any(i["type"] == "userMessage" for i in turn["items"])
            and not s.get("input:" + sid + ":" + tid)
        ):
            if not state.get("compact"):
                state["choice"] = uid()
            state.update(compact=True, source="unknown", job=None)
            s.put("channel:" + sid, state)
        if turn["status"] == "completed" and not s.get("skip-turn:" + sid + ":" + tid):
            for item in turn["items"]:
                if (
                    item["type"] == "agentMessage"
                    and item.get("phase") != "commentary"
                    and not item.get("questions")
                ):
                    channels.publish(
                        app,
                        sid,
                        tid + ":" + str(item["id"]),
                        item["text"],
                        source_at=turn["completedAt"],
                    )
        elif turn["status"] == "failed" and tid != state["anchor"]:
            channels.publish(app, sid, tid + ":failed", "Codex · ошибка выполнения", success=False)
        state["anchor"] = tid
        s.put("channel:" + sid, state)


def run_codex(stop):
    from harness_bridge.stats import App

    s = Store()
    app = App(s, s.get("owner"))
    c = None
    try:
        while not stop.wait(5):
            for ses in subscriptions(s, "codex"):
                if stop.is_set():
                    break
                if not can_read(s, ses):
                    continue
                sid = ses["sid"]
                state = channels.get(s, sid)
                try:
                    if not c:
                        c = Codex()
                    from harness_bridge.drivers import external

                    remote = external(s, sid)
                    thread = c.call("thread/read", threadId=remote, includeTurns=False)["thread"]
                    if (
                        thread["id"] != remote
                        or project(thread["cwd"]) != Path(ses["path"])
                        or thread.get("parentThreadId")
                    ):
                        raise Offline("Ветка изменилась")
                    turns = recent(c, remote, state["anchor"])
                    if stop.is_set():
                        break
                    try:
                        from harness_bridge.goal_cards import sync

                        goal = c.call("thread/goal/get", threadId=remote).get("goal")
                        if not stop.is_set():
                            s.atomic(sync, s, sid, goal)
                    except (Offline, KeyError):
                        pass
                    s.atomic(ingest, app, ses, state, turns)
                    s.put("feed_error:" + sid, None)
                except Exception as exc:
                    if not s.get("feed_error:" + sid):
                        s.event("feed_error", sid, error=type(exc).__name__)
                        s.put("feed_error:" + sid, True)
                    if c and c.p.poll() is not None:
                        c.close()
                        c = None
    finally:
        if c:
            c.close()
        s.db.close()
