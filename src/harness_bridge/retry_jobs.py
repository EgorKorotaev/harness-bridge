"""Recover a failed input or fetch a specific Codex turn. Never guess the latest turn."""

from contextlib import closing
import json
from pathlib import Path
import threading

from harness_bridge import cards, channels
from harness_bridge.catalog import project, visible
from harness_bridge.clients import Codex
from harness_bridge.dialog_state import badge
from harness_bridge.i18n import fragment
from harness_bridge.store import uid


def submitted(s, job):
    j = job["id"]
    return bool(job["turn"] or s.get("attempt:" + j) or s.get("submission:" + j))


def classify(s, job, data, error):
    if not error or job["state"] != "running" or not job["mid"]:
        return
    j = job["id"]
    if s.get("quiet_job:" + j) or s.get("live_final:" + j):
        return
    body = json.loads(job["body"])
    if body.get("goal") or body.get("native") or not (body.get("files") or body.get("text")):
        return
    if submitted(s, job):
        if job["h"] == "codex":
            return "recover_output"
        return
    if data.get("uncertain") or s.get("remote:" + j):
        return
    if str(data.get("reason", "")).lower() in (
        "offline", "timeout", "timeouterror", "timeoutexpired", "connectionerror",
        "connectionreseterror", "opencode session", "opencode unavailable",
    ):
        return "recover_input"


def option(s, job):
    if not job or job["state"] != "interrupted" or not job["sid"] or not job["mid"]:
        return
    j = job["id"]
    if job["stage"] == "recover_input" and not submitted(s, job):
        return ("📤 Отправить заново", "retry_input", j, s.get("retry_id:" + j))
    if job["stage"] == "recover_output" and job["h"] == "codex":
        if job["turn"] or s.get("submission:" + j):
            return ("📥 Получить ответ", "fetch_output", j, s.get("retry_id:" + j))
        return ("📜 История", "history_view", job["sid"], 0)


def add_options(s, job, options, index):
    button = option(s, job)
    if button:
        options.append((fragment(s, button[0]) + " " + str(index), *button[1:]))


def offer(app, j, detail=None):
    job = app.job(j)
    button = option(app.s, job)
    if not button:
        return
    title = badge(app.s, job["sid"], True) + " " + job["h"] + " · №" + str(job["mid"])
    if not detail:
        if button[1] == "retry_input":
            detail = "Запрос не отправлен. Повторить с исходным вложением?" if json.loads(
                job["body"]
            ).get("files") else "Запрос не отправлен. Повторить?"
        elif button[1] == "fetch_output":
            detail = "Связь прервалась. Можно получить ответ без повторного запуска."
        else:
            detail = "Запуск не подтверждён. Проверь историю перед повтором."
    app.say(
        title + "\n" + fragment(app.s, detail),
        [button, ("🗑️ Снять", "drop_retry", j, app.s.get("retry_id:" + j))],
        job["mid"], dict(sid=job["sid"], job=j, ui="retry:" + j), ttl=86400,
    )


def available(app, job):
    if not job or app.s.get("pause") or app.s.get("owner") != app.owner:
        return False
    sid = job["sid"]
    session = app.session(sid)
    return bool(session and session["h"] == job["h"] and not app.s.get("ended:" + sid)
                and visible(app.s, sid, session["path"]))


def clear(s, j):
    cards.close(s, "retry:" + j)
    s.sql("delete from kv where k=?", "retry_id:" + j)


def action(app, op, j, token):
    s, job = app.s, app.job(j)
    button = option(s, job)
    if not available(app, job) or not button or not token or s.get("retry_id:" + j) != token:
        return app.say("Запрос устарел.", menu=True)
    if op != "drop_retry" and op != button[1]:
        return app.say("Запрос устарел.", menu=True)
    sid = job["sid"]
    if op == "retry_input" and s.get("paused_queue:" + sid):
        return offer(app, j, "Очередь на паузе. Продолжи её перед повтором.")
    if app.edit == (s.get("view:retry:" + j) or {}).get("mid"):
        app.edit = None
    clear(s, j)
    if op == "drop_retry":
        s.sql("update jobs set state='cancelled' where id=?", j)
        app.toast = "Запрос снят"
    elif op == "retry_input":
        s.sql("update jobs set state='held',stage=null where id=?", j)
        s.sql("delete from kv where k=?", "result:" + j)
        if app.active(sid) or s.one("select 1 from jobs where sid=? and state='queued'", sid):
            app.busy(app.job(j), app.active(sid))
        else:
            app.dispatch(j, sid)
        app.toast = "Принято"
    else:
        # Codex reads can take seconds. Never hold the input transaction during I/O.
        revision = uid()
        s.put("retry_id:" + j, revision)
        session = app.session(sid)
        args = (app.events, j, revision, s.get("external_id:" + sid, sid), session["path"],
                job["turn"], s.get("submission:" + j))
        threading.Thread(target=read_result, args=args, daemon=True).start()
        app.toast = "Проверяю ответ"
    if app.edit:
        app.review()


def read_result(events, j, token, sid, path, turn, client_id):
    data = dict(token=token, sid=sid, path=path)
    try:
        with closing(Codex()) as client:
            info = client.call("thread/read", threadId=sid, includeTurns=False)["thread"]
            if info["id"] != sid or info.get("archived") or project(info["cwd"]) != Path(path):
                return
            cursor = None
            seen = set()
            while True:
                page = client.call("thread/turns/list", threadId=sid, limit=30,
                                   itemsView="summary", cursor=cursor)
                for item in page["data"]:
                    if turn:
                        matched = item["id"] == turn
                    else:
                        matched = client_id and any(
                            row["type"] == "userMessage" and row.get("clientId") == client_id
                            for row in item["items"]
                        )
                    if not matched:
                        continue
                    if item["status"] == "completed":
                        data["turn"] = item["id"]
                        data["answers"] = [
                            (row["id"], row["text"]) for row in item["items"]
                            if row["type"] == "agentMessage" and row.get("phase") != "commentary"
                            and not row.get("questions") and row.get("text", "").strip()
                        ]
                    return
                cursor = page.get("nextCursor")
                if not cursor or cursor in seen:
                    return
                seen.add(cursor)
    except Exception as exc:
        # A failed read cannot establish that the earlier request was never sent.
        data["read_error"] = type(exc).__name__
    finally:
        events.put((j, "retry_read", data))


def received(app, job, data):
    s = app.s
    if not available(app, job) or job["state"] != "interrupted" or job["stage"] != "recover_output":
        return
    j, sid = job["id"], job["sid"]
    if (s.get("retry_id:" + j) != data["token"] or data["sid"] != s.get("external_id:" + sid, sid)
            or app.session(sid)["path"] != data["path"]):
        return
    if not data.get("answers"):
        if data.get("read_error"):
            s.event("reply_read_failed", sid, job=j, error=data["read_error"])
        offer(app, j, "Ответ пока недоступен. Запрос не повторялся.")
        return
    clear(s, j)
    s.sql("update jobs set state='done',turn=?,stage='recovered' where id=?", data["turn"], j)
    for ident, text in data["answers"]:
        channels.publish(app, sid, data["turn"] + ":" + ident, text, job=job,
                         automatic=False, snapshot=True)
