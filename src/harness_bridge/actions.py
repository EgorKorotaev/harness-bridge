"""Session-bound action cards. Callback data in Telegram is always an opaque key."""

from harness_bridge.i18n import fragment

import json
import queue
import subprocess
from pathlib import Path

from harness_bridge import channels
from harness_bridge import native_actions as native
from harness_bridge.catalog import register_visible, safe, visible
from harness_bridge.drivers import is_draft
from harness_bridge.clients import Codex, Offline, oc
from harness_bridge.store import uid


def receipt(app, job, kind, data):
    s = app.s
    sid, j = job["sid"], job["id"]
    app.live.pop(j, None)
    s.sql("update jobs set state='done',stage='принято' where id=?", j)
    s.event("end", sid, job=j, status="accepted")
    if kind == "forked":
        row = data["row"]

        source = app.session(sid)
        if not source or row[1] != source["h"] or source["path"] != row[2]:
            return app.say("Проверь новую ветку на ПК.")
        local = register_visible(s, row, new_only=True)
        if local is None:
            app.say("Проверь новую ветку на ПК.")
            return
        from harness_bridge.dialog_state import touch

        touch(s, local, False)
        app.say(
            "🌿 /fork · "
            + row[1]
            + " · "
            + Path(row[2]).name
            + "\n"
            + safe(row[4])
            + fragment(app.s, "\nОтветь на это сообщение для работы в новой ветке."),
            route={"sid": local},
            localize=False,
        )
    else:
        if (
            data["watch"]
            and not channels.get(s, sid).get("on")
            and visible(s, sid, app.session(sid)["path"])
            and not s.get("pause")
        ):
            channels.set_channel(
                s, sid, True, anchor=data["anchor"], owner=app.owner, origin="command"
            )
        from harness_bridge.dialog_state import touch

        touch(s, sid, False)
        app.react(job["mid"], "👌")
        if not data["watch"]:
            app.say(
                fragment(app.s, "OpenCode принял /") + data["name"] + " " + data["arg"],
                route={"sid": sid, "job": j, "ui": "native:" + sid},
                localize=False,
            )
    if s.get("paused_queue:" + sid):
        return
    if kind == "native_sent" and data["watch"]:
        # Existing local-busy polling releases queued prompts after OpenCode is idle.
        s.sql("update jobs set turn='local' where sid=? and state='queued'", sid)
    else:
        s.sql(
            """update jobs set state='ready' where rowid=(select min(rowid) from jobs
                 where sid=? and state='queued')""",
            sid,
        )


def label(ses):
    return safe(f"{ses['h']} · {Path(ses['path']).name} · {ses['title']}")[:160]


def usable(app, sid):
    row = app.session(sid)
    return row and not is_draft(app.s, sid) and visible(app.s, sid, row["path"])


def goal_status(client, sid):
    goal = client.call("thread/goal/get", threadId=sid).get("goal")
    return goal["status"] + " · " + safe(goal["objective"])[:550] if goal else "Нет цели"


def picker(app, mid, name, arg, offset=0):
    rows = [
        row
        for row in app.s.sql("select * from sessions order by last desc,sid")
        if usable(app, row["sid"])
    ]
    lines = ["🎯 /goal · выбери диалог" if name == "goal" else "⚡ Действия · выбери диалог"]
    keys = []
    page_rows = rows[offset : offset + 5]
    states = {}
    if name == "goal" and not arg and any(r["h"] == "codex" for r in page_rows):
        from contextlib import closing

        with closing(Codex()) as c:
            for r in page_rows:
                if r["h"] == "codex":
                    try:
                        states[r["sid"]] = goal_status(c, r["sid"])
                        app.s.put(
                            "active_goal:" + r["sid"], states[r["sid"]].startswith("active ·")
                        )
                    except Offline:
                        states[r["sid"]] = "Статус недоступен"
    for i, row in enumerate(page_rows, 1):
        info = ""
        if name == "goal" and not arg:
            summary = states.get(row["sid"]) or app.s.get("goal_view:" + row["sid"])
            if summary:
                info = "\n    " + safe(summary)[:90]
        lines.append(f"{i}. {label(row)}" + info)
        keys.append((str(i), "native", mid, row["sid"], name, arg, None))
    buttons = [keys] if keys else []
    for title, page in [("← Назад", offset - 5), ("Дальше →", offset + 5)]:
        if 0 <= page < len(rows):
            buttons.append((title, "native_page", mid, name, arg, page))
    if not keys:
        lines.append("Сначала начни диалог.")
    return app.say("\n".join(lines), buttons + [("Закрыть", "close")], menu=True)


def route(app, m, cmd, arg):
    mid = m["message_id"]
    app.temporary = True
    if not m.get("text") or m.get("_files") or m.get("external_reply"):
        return app.say("Отправь команду текстом без вложений.", mid=mid)
    name = cmd[1:]
    if name == "actions" and arg:
        name, _, arg = arg.partition(" ")
        name = name.lstrip("/")
        if not name or name.startswith("_"):
            return app.say("Укажи название команды.", mid=mid)
    if name in ("plan", "compact", "fork", "settings") and arg:
        return app.say("Для этого действия аргументы не нужны.", mid=mid)
    parent = m.get("reply_to_message")
    if not parent:
        return picker(app, mid, name, arg)
    ref, r, _ = app.reply_route(m)
    if not r or r["note"] or r["question"] or not usable(app, r["sid"]):
        return app.say("Диалог недоступен. Открой /actions без Reply.", mid=mid)
    sid = r["sid"]
    rid = app.s.get("result_ref:" + str(ref), "")
    prefix = app.session(sid)["h"] + ":" + sid + ":"
    point = rid[len(prefix) :].split(":")[0] if rid and rid.startswith(prefix) else None
    if name == "fork" and not point:
        return app.say(
            "Нет точной границы этого ответа. Для ветки с конца открой /fork без Reply.",
            mid=mid,
        )
    return show(app, mid, sid, name, arg, point)


def show(app, mid, sid, name, arg, point, offset=0):
    if not usable(app, sid):
        return app.say("Диалог недоступен.", menu=True)
    ses = app.session(sid)
    if ses["h"] not in ("codex", "opencode") or app.s.get("external_id:" + sid):
        return app.say("Действие недоступно для выбранного клиента.", menu=True)
    from harness_bridge.dialog_state import badge

    head = badge(app.s, sid) + " " + label(ses)
    is_oc = ses["h"] == "opencode"

    def select(text, key, params=""):
        return (text, "native", mid, sid, key, params, point)

    close = ("Закрыть", "close")
    back = select("‹ Действия", "actions")
    if name in ("actions", "_extras"):
        if name == "actions":
            keys = [
                [select("🎯 /goal", "goal"), select("🔍 /review", "review")],
                [select("🌿 /fork", "fork"), select("📦 /compact", "compact")],
                select("⚙ Настройки · Plan", "plan"),
            ]
            if is_oc:
                keys.append(select("Команды OpenCode", "_extras"))
            return app.say(
                head + fragment(app.s, "\n⚡ Действия · /review в тестировании"),
                keys + [close],
                menu=True,
            )
        if not is_oc:
            return app.say("Нет команд OpenCode.", menu=True)
        catalog = native.commands(ses["path"])
        extra = [k for k in catalog if k not in (*native.BUILTINS, "plan", "actions", "settings")]
        lines = [head, "Команды OpenCode · /actions имя аргументы"]
        keys = []
        for i, k in enumerate(extra[offset : offset + 6], 1):
            lines.append(f"{i}. /{k} · {safe(catalog[k])[:180]}")
            keys.append(select("/" + k if len(k) < 29 else str(i), k))
        for title, n in (("←", offset - 6), ("→", offset + 6)):
            if 0 <= n < len(extra):
                keys.append((title, "native", mid, sid, name, arg, point, n))
        return app.say("\n".join(lines), keys + [back, close], menu=True)
    if name == "goal" and not arg:
        desc = "Для новой цели ответь на сообщение диалога /goal и текстом задачи."
        if is_oc:
            desc += "\nOpenCode не сообщает статус цели через API."
        else:
            c = Codex()
            try:
                state = goal_status(c, sid)
            finally:
                c.close()
            app.s.put("active_goal:" + sid, state.startswith("active ·"))
            desc = state + "\n" + desc
        controls = native.CONTROL
        if not is_oc:
            controls = (
                ()
                if state == "Нет цели"
                else ("pause" if state.startswith("active ·") else "resume", "clear")
            )
        if not is_oc and state.startswith("complete ·"):
            controls = ("clear",)
        keys = [select("/goal " + op, name, op) for op in controls]
        return app.say(head + "\n🎯 " + desc, keys + [back, close], menu=True)
    if name in ("settings", "plan") and not arg:
        if is_oc:
            current = oc("session/" + sid)["data"]["agent"]
        else:
            current = app.s.get("collaboration:" + sid) or "default"
        return app.say(
            head
            + fragment(app.s, "\nРежим · ")
            + str(current)
            + fragment(app.s, "\nДля следующих запросов."),
            [
                select("Plan", "plan", "plan"),
                select(
                    "Build" if is_oc else "Default",
                    "plan",
                    "build" if is_oc else "default",
                ),
                back,
                close,
            ],
            menu=True,
        )
    action = {"name": name, "arg": arg}
    if name == "plan":
        if arg not in ("plan", "build" if is_oc else "default"):
            return app.say("Неизвестный режим.", menu=True)
        return submit(app, mid, sid, action)
    desc = ""
    if name == "fork":
        action["point"] = point
        desc = "Включая выбранный ответ." if point else "С конца текущей истории."
    elif name == "review":
        if arg and not is_oc:
            return app.say("В Codex доступен /review без аргументов.", menu=True)
        desc = "Тестовый режим" if arg else "Тестовый режим · проверка незакоммиченных изменений."
    elif name == "compact":
        desc = "Сжать контекст диалога."
    elif name == "goal":
        desc = "Управление целью" if arg in native.CONTROL else "Новая цель"
    elif is_oc:
        catalog = native.commands(ses["path"])
        if name not in catalog:
            return app.say("Команда недоступна для проекта.", [back, close], menu=True)
        action["description"] = catalog[name]
        desc = safe(catalog[name])[:500]
    else:
        return app.say("Команда недоступна для Codex.", [back, close], menu=True)
    if len(arg) > 2900:
        return app.say("Сократи аргумент до 2900 символов.", menu=True)
    if (
        is_oc
        and name not in ("fork", "plan", "compact")
        and not (name == "goal" and arg in ("pause", "clear"))
        and not channels.get(app.s, sid).get("on")
    ):
        desc += "\nОтветы этой сессии будут приходить в Telegram."
    return app.say(
        head + "\n/" + name + " " + safe(arg) + "\n" + desc,
        [("Подтвердить", "native_submit", mid, sid, action), back, ("Отмена", "close")],
        menu=True,
    )


def submit(app, mid, sid, action):
    if not usable(app, sid):
        return app.say("Диалог недоступен.", menu=True)
    s = app.s
    ses = app.session(sid)
    name, arg = action["name"], action["arg"]
    active = app.active(sid)
    if active:
        if (
            ses["h"] == "codex"
            and name == "goal"
            and arg in ("pause", "clear")
            and active["id"] in app.live
            and app.live[active["id"]].session.get("goal")
            and app.control(active["id"], "goal_control", arg)
        ):
            return app.finish_menu("Запрошено изменение цели")
        return app.say("Диалог занят. Дождись завершения хода.", menu=True)
    if name == "plan" and ses["h"] == "codex":
        s.put("collaboration:" + sid, arg)
        return app.finish_menu("Codex · " + arg.title())
    if not mid or s.one("select 1 from jobs where mid=?", mid):
        return app.say("Открой /actions заново.", menu=True)
    job = uid()
    body = {"text": arg, "files": [], "native": action, "goal": name == "goal"}
    s.sql(
        "insert into jobs values(?,?,?,?,?,'ready',?,null,?,null)",
        job,
        s.now(),
        mid,
        sid,
        ses["h"],
        json.dumps(body),
        s.now(),
    )
    s.event("route", sid, way="action", job=job)
    if name == "goal" and ses["h"] == "opencode":
        s.put("goal_view:" + sid, fragment(app.s, "запрос · ") + safe(arg)[:70])
    return app.finish_menu("Принято")


def callback(app, op, args):
    if args[0] is None:
        args = (app.edit, *args[1:])

    if op == "native_submit":
        return submit(app, *args)
    try:
        if op == "native_page":
            return picker(app, *args)
        return show(app, *args)
    except (
        Offline,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        queue.Empty,
        subprocess.TimeoutExpired,
    ) as exc:
        app.s.event("actions_unavailable", source="bridge", error=type(exc).__name__)
        return app.say("Не удалось открыть действие. Проверь клиент.", menu=True)
