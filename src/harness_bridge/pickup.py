"""Show recent desktop candidates. Explicit attachment never starts a model."""

from harness_bridge.i18n import fragment

from pathlib import Path
from harness_bridge.clients import Codex, oc, Offline
from harness_bridge.catalog import describe, register, visible, discover
from harness_bridge.output import time_msk
from harness_bridge.session_feed import text_of
from harness_bridge.adapters import available
from harness_bridge import channels


def candidates(s, h):
    for row in s.sql(
        "select sid,last as at,path,title from sessions where h=? order by last desc", h
    ):
        if visible(s, row["sid"], row["path"]):
            yield row


def recent(s, h):
    rows = sorted(discover(h), key=lambda r: r[5], reverse=True)
    best = None
    client = Codex() if h == "codex" else None
    try:
        for sid, _, path, model, title, stamp in rows:
            if best and stamp < best[0]:
                break
            from harness_bridge.drivers import bind

            local = bind(s, h, sid)
            if not visible(s, local, path) or s.get("qa:" + local):
                continue
            if s.one("select 1 from jobs where sid=? and state in ('running','stopping')", local):
                continue
            try:
                if client:
                    turns = client.call(
                        "thread/turns/list", threadId=sid, limit=15, itemsView="summary"
                    )["data"]
                    inputs = [
                        (r["id"], r["startedAt"])
                        for r in turns
                        if r.get("startedAt")
                        and any(x["type"] == "userMessage" for x in r["items"])
                    ]
                    status = "история · только просмотр"
                else:
                    inputs = [
                        (x["id"], x["time"]["created"] / 1000)
                        for x in oc(
                            "session/" + sid + "/message", type="user", order="desc", limit=15
                        )["data"]
                    ]
                    status = "работает" if sid in oc("session/active")["data"] else "в покое"
            except (Offline, KeyError, TypeError):
                continue
            for ident, at in inputs:
                if s.get("input:" + local + ":" + ident) or s.one(
                    "select 1 from jobs where sid=? and (turn=? or (mid is not null and at-2<=? and updated+2>=?))",
                    local,
                    ident,
                    at,
                    at,
                ):
                    continue
                if not best or at > best[0]:
                    local = register(s, (sid, h, path, model, title, stamp))
                    best = (at, local, path, title, status)
                break
        return best
    finally:
        if client:
            client.close()


def show_recent(app, mid):
    lines = ["С компьютера", "Последний ввод · источник требует проверки"]
    buttons = []
    for h, name in (("codex", "Codex"), ("opencode", "OpenCode")):
        try:
            candidate = recent(app.s, h)
        except Exception:
            lines.append(name + fragment(app.s, " · клиент недоступен"))
            continue
        if not candidate:
            lines.append(name + fragment(app.s, " · нет доступных диалогов"))
            buttons.append((fragment(app.s, "Недавние · ") + name, "list", h, None, None, 0, ""))
            continue
        at, sid, path, title, status = candidate
        enabled = channels.get(app.s, sid).get("on")
        lines.append(
            f"{name} · {Path(path).name}\n{title}\n{time_msk(at)} · {status}"
            + (" · подключено" if enabled else "")
        )
        options = [("Другие", "list", h, None, None, 0, "")]
        if not enabled:
            options.insert(0, (fragment(app.s, "Взять · ") + name, "attach", h, sid, path))
        buttons.append(options)
    app.say("\n\n".join(lines), buttons + [("Закрыть", "close")], mid=mid, menu=True)


SUPPORTED = frozenset({"codex", "opencode"})


def snapshot(h, sid):
    if h not in SUPPORTED:
        raise Offline("Действие недоступно для выбранного клиента.")
    if h == "opencode":
        base = "session/" + sid
        data = oc(base)["data"]
        if data.get("parentID") or data["time"].get("archived"):
            raise Offline("Архив")
        rows = oc(base + "/message", order="desc", limit=100)["data"]
        stable = next(
            (
                r["id"]
                for r in rows
                if r["type"] != "assistant" or r.get("time", {}).get("completed")
            ),
            "empty",
        )
        answer = next(
            ((r["id"], text_of(r)) for r in rows if r.get("finish") == "stop" and text_of(r)), None
        )
        questions = [
            dict(method=k, id=q["id"], params=q)
            for k in ("permission", "form")
            for q in oc(base + "/" + k)["data"]
            if q.get("sessionID", sid) == sid
        ]
        status = "работает" if sid in oc("session/active")["data"] else "в покое"
        if questions:
            status = f"открытых вопросов · {len(questions)}"
        return describe(h, data), stable, answer, questions, status
    c = Codex()
    try:
        thread = c.call("thread/read", threadId=sid, includeTurns=False)["thread"]
        if thread.get("parentThreadId"):
            raise Offline("Дочерняя сессия")
        turns = c.call("thread/turns/list", threadId=sid, limit=50, itemsView="summary")["data"]
        answer = next(
            (
                (t["id"] + ":" + i["id"], i["text"])
                for t in turns
                if t.get("status") == "completed"
                for i in reversed(t["items"])
                if i["type"] == "agentMessage"
                and i.get("phase") != "commentary"
                and i.get("text")
                and not i.get("questions")
            ),
            None,
        )
        status = (
            "история · только просмотр, вопросы на ПК"
            if not available(thread)
            else "доступно продолжение"
        )
        return describe(h, thread), turns[0]["id"] if turns else "empty", answer, [], status
    finally:
        c.close()


def attach(app, h, sid, path):
    s = app.s
    ses = app.session(sid)
    if (
        not ses
        or ses["path"] != path
        or ses["h"] != h
        or not visible(s, sid, path)
        or s.get("pause")
    ):
        return app.say("Проверь доступность проекта.", menu=True)
    if channels.get(s, sid).get("on") or app.active(sid):
        return app.say("Сессия уже подключена или занята мостом.", menu=True)
    try:
        from harness_bridge.drivers import external

        remote = external(s, sid)
        info, anchor, answer, requests, status = snapshot(h, remote)
    except Exception:
        return app.say("Не удалось сверить сессию. Проверь клиент.", menu=True)
    if info[0] != remote or info[2] != path:
        return app.say("Сессия изменилась.", menu=True)
    state = channels.set_channel(s, sid, True, owner=app.owner, anchor=anchor, origin="pickup")
    s.put("selected:" + h, sid)
    s.put("current_session", sid)
    s.put("next", None)
    s.sql("update sessions set model=?,last=? where sid=?", info[3], s.now(), sid)
    until = time_msk(ses["until"]) if ses["until"] else "на сессию"
    app.say(
        f"{h} · {ses['title']}\n{status}{fragment(app.s, '\nПрава моста · ')}{ses['mode']} · {until}{fragment(app.s, '\nПрава локального клиента не изменены.')}",
        [("Закрыть", "close")],
        menu=True,
    )
    if answer:
        channels.publish(app, sid, *answer, snapshot=True)
    if requests:
        app.sync_external(ses, state, requests, False, [])


def review_previous(app, h, sid, deliver=False):
    """Offer the gap after a legacy job without implicitly subscribing."""
    s = app.s
    ses = app.session(sid)
    if (
        not ses
        or ses["h"] != h
        or s.get("selected:" + h) != sid
        or channels.get(s, sid)
        or not visible(s, sid, ses["path"])
    ):
        return app.say("Выбор изменился.", menu=True)
    job = s.one(
        """select * from jobs where h=? and sid=? and mid is not null and turn is not null
                 and state in ('done','stopped') order by at desc limit 1""",
        h,
        sid,
    )
    if not job:
        return app.say("Нет подтверждённого запроса.", menu=True)
    try:
        from harness_bridge.drivers import external

        remote = external(s, sid)
        info, _, _, questions, status = snapshot(h, remote)
        if info[2] != ses["path"] or info[0] != remote:
            raise Offline("session")
        if h == "opencode":
            from harness_bridge.session_feed import newer

            rows = newer(oc, "session/" + remote + "/", job["turn"])
            idle = next((i for i, x in enumerate(rows) if x["type"] == "idle"), len(rows))
            answers = [
                (r["id"], text_of(r))
                for r in rows[idle + 1 :]
                if r.get("finish") == "stop" and text_of(r)
            ]
        else:
            from harness_bridge.codex_feed import recent as turns

            c = Codex()
            try:
                answers = [
                    (r["id"] + ":" + a["id"], a["text"])
                    for r in turns(c, remote, job["turn"])[1:]
                    if r["status"] == "completed"
                    for a in r["items"]
                    if a["type"] == "agentMessage"
                    and a.get("phase") != "commentary"
                    and a.get("text")
                ]
            finally:
                c.close()
    except Exception:
        return app.say("Не удалось сверить ветку с клиентом.", menu=True)
    missed = [(i, t) for i, t in answers if not s.get("result:" + channels.result_id(h, sid, i))]
    if deliver:
        if [i for i, t in missed] != deliver:
            return app.say("История изменилась. Проверь заново.", menu=True)
        for i, t in missed:
            channels.publish(app, sid, i, t, job=job, automatic=False, quiet=True, snapshot=True)
        return app.finish_menu("Готово")
    buttons = [("Подключить", "attach", h, sid, ses["path"]), ("Закрыть", "close")]
    if missed:
        buttons.insert(0, ("Получить ответы", "legacy", h, sid, [i for i, t in missed]))
    return app.say(
        f"{ses['title']} · {status}{fragment(app.s, '\nПосле прошлого задания · ')}{len(missed)}{fragment(app.s, ' ответов\nОткрытых вопросов · ')}{len(questions)}",
        buttons,
        menu=True,
    )
